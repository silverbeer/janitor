"""Configuration loading for Janitor.

Settings resolve in the following precedence order (highest first):

1. Explicit CLI flags (handled in command modules).
2. Environment variables prefixed with ``JANITOR_``.
3. Values from ``~/.config/janitor/config.toml``.
4. Built-in defaults defined on the models below.
"""

from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from janitor.models.disk import DEFAULT_DISK_ERROR_PERCENT, DEFAULT_DISK_WARN_PERCENT

#: A ``Path`` that expands a leading ``~`` at validation time. Config path fields
#: use this so ``"~/gitrepos"`` becomes an absolute path on load — otherwise
#: ``Path("~/gitrepos").is_dir()`` is always False (only ``expanduser()`` expands
#: ``~``) and downstream scans/discovery silently find nothing.
ExpandedPath = Annotated[Path, AfterValidator(lambda p: p.expanduser())]

__all__ = [
    "DiskConfig",
    "DockerConfig",
    "GitConfig",
    "JanitorConfig",
    "K3sConfig",
    "LogsConfig",
    "SupabaseConfig",
    "SupabaseProjectConfig",
    "config_path",
    "get_config",
    "load_config",
]

#: Default role -> password map for local user sync (DEV credentials only).
_DEFAULT_ROLE_PASSWORDS = {
    "admin": "admin123",
    "default": "fan123",
}


def config_path() -> Path:
    """Return the path to the user config file, honoring ``XDG_CONFIG_HOME``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "janitor" / "config.toml"


class DockerConfig(BaseModel):
    """Docker cleanup defaults."""

    prune_volumes: bool = Field(
        default=False,
        description="Include unused volumes in aggressive prune operations.",
    )
    prune_build_cache: bool = Field(
        default=True,
        description="Remove build cache during reclaim.",
    )
    build_cache_max_age_hours: int = Field(
        default=24,
        ge=0,
        description=(
            "`jt docker maintain` removes build cache unused for longer than this, "
            "dangling or not. 0 keeps the old behaviour: dangling cache only. "
            "24 h, because one busy day of builds added ~19 GB (SB-2305)."
        ),
    )
    build_cache_warn_gb: float = Field(
        default=15.0,
        ge=0,
        description=(
            "`jt doctor` warns when Docker's build cache exceeds this many GB; 0 disables."
        ),
    )
    log_file: ExpandedPath = Field(
        default_factory=lambda: (
            Path.home() / "Library" / "Logs" / "janitor" / "docker-maintain.log"
        ),
        description="Where the scheduled `jt docker maintain` writes its output (SB-1993).",
    )
    schedule_daily: bool = Field(
        default=True,
        description=(
            "Run every day instead of weekly. Busy build days add tens of GB, more "
            "than a weekly run can keep up with (SB-2305)."
        ),
    )
    schedule_weekday: int = Field(
        default=0,
        ge=0,
        le=6,
        description="Weekly run day (launchd: 0 = Sunday); ignored when schedule_daily.",
    )
    schedule_hour: int = Field(default=4, ge=0, le=23, description="Run hour (local).")
    schedule_minute: int = Field(
        default=30, ge=0, le=59, description="Run minute; after k3s maintain at 04:00."
    )


class K3sConfig(BaseModel):
    """Where the cluster's container runtime lives and which cluster owns it."""

    node_exec: list[str] | None = Field(
        default=None,
        description=(
            "Prefix that runs a command on the k3s node, e.g. ['rdctl', 'shell', '--', "
            "'sudo'] for Rancher Desktop's VM. Default: that when `rdctl` is on PATH, "
            "else run directly (on the node itself)."
        ),
    )
    kube_context: str | None = Field(
        default=None,
        description=(
            "kubectl context whose workloads decide which images are in use. Default: "
            "'rancher-desktop' with Rancher Desktop, else the current context. Must be "
            "the cluster that owns the runtime, or every image looks unused."
        ),
    )
    trim_paths: list[str] | None = Field(
        default=None,
        description=(
            "Node mount points `jt k3s trim` discards. Default: ['/mnt/data'] (Rancher "
            "Desktop's data disk, which also backs /var/lib), else ['/']."
        ),
    )
    buildkit_addr: str | None = Field(
        default=None,
        description=(
            "buildkitd socket on the node, for build-cache size and prune. Default: "
            "'unix:///run/buildkit/buildkitd.sock' with Rancher Desktop, else none "
            "(build cache is skipped)."
        ),
    )
    build_cache_warn_gb: float = Field(
        default=20.0,
        description="`jt doctor` warns when the node's BuildKit cache exceeds this many GB.",
    )
    state_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / ".janitor" / "state" / "k3s-maintain.json",
        description="Last real `jt k3s maintain` run, read by `jt doctor`.",
    )
    log_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / "Library" / "Logs" / "janitor" / "k3s-maintain.log",
        description="Where the scheduled run writes its output.",
    )
    schedule_daily: bool = Field(
        default=False,
        description=(
            "Run every day instead of weekly. Space freed inside the VM only returns "
            "to the host on fstrim, so busy weeks need it (SB-1990)."
        ),
    )
    schedule_weekday: int = Field(
        default=0, ge=0, le=6, description="Weekly run day (launchd: 0 = Sunday)."
    )
    schedule_hour: int = Field(default=4, ge=0, le=23, description="Run hour (local).")
    schedule_minute: int = Field(default=0, ge=0, le=59, description="Run minute.")
    stale_after_days: int = Field(
        default=10,
        ge=1,
        description="`jt doctor` warns when the last real maintain run is older than this.",
    )

    @property
    def stale_days(self) -> int:
        """The doctor threshold for the cadence: a daily job is stale after 2 days."""
        return min(self.stale_after_days, 2) if self.schedule_daily else self.stale_after_days

    reference_context: str | None = Field(
        default=None,
        description=(
            "kubectl context of the reference (prod) cluster, e.g. 'lke560651-ctx'. "
            "`jt doctor` compares the local cluster's Kubernetes minor version to it. "
            "Default: none (the check reports unknown)."
        ),
    )
    version_lag_warn: int = Field(
        default=1,
        ge=0,
        description=(
            "`jt doctor` warns when the local cluster is more than this many Kubernetes "
            "minor versions behind `reference_context`."
        ),
    )


class DiskConfig(BaseModel):
    """Disk scanning defaults."""

    scan_paths: list[ExpandedPath] = Field(
        default_factory=lambda: [Path.home()],
        description="Roots scanned for largest files and directories.",
    )
    top_n: int = Field(default=20, ge=1, le=500, description="Entries to report.")
    min_size_mb: int = Field(
        default=100,
        ge=0,
        description="Ignore files/dirs smaller than this when scanning.",
    )
    warn_percent: float = Field(
        default=DEFAULT_DISK_WARN_PERCENT,
        ge=0,
        le=100,
        description="Filesystem usage at which jt doctor reports a warning.",
    )
    error_percent: float = Field(
        default=DEFAULT_DISK_ERROR_PERCENT,
        ge=0,
        le=100,
        description="Filesystem usage at which jt doctor reports a critical issue.",
    )
    cargo_roots: list[ExpandedPath] = Field(
        default_factory=lambda: [Path.home() / "gitrepos"],
        description=(
            "Directories whose immediate children are checked for a Rust `target/` "
            "beside a Cargo.toml (SB-2064)."
        ),
    )
    cargo_clean_min_gb: float = Field(
        default=1.0,
        ge=0,
        description="`jt disk cargo-clean` skips `target/` dirs smaller than this.",
    )
    cargo_warn_gb: float = Field(
        default=10.0,
        ge=0,
        description="jt doctor warns when one `target/` exceeds this. 0 disables the row.",
    )


class LogsConfig(BaseModel):
    """Log discovery and rotation defaults."""

    paths: list[ExpandedPath] = Field(
        default_factory=lambda: [Path("/var/log"), Path.home() / "Library" / "Logs"],
        description="Directories scanned for log files.",
    )
    max_age_days: int = Field(
        default=30,
        ge=0,
        description="Logs older than this are eligible for cleanup.",
    )
    min_size_mb: int = Field(default=10, ge=0, description="Report logs above this size.")


class SupabaseProjectConfig(BaseModel):
    """Per-project Supabase backup/restore overrides.

    Unset (``None``) numeric fields fall back to the shared
    :class:`SupabaseConfig` defaults, so a project only declares what differs.
    """

    backup_dir: ExpandedPath | None = Field(
        default=None,
        description="Override the shared backup dir for this project.",
    )
    retention_count: int | None = Field(
        default=None,
        ge=0,
        description="Keep this many newest backups (0 = unlimited).",
    )
    retention_days: int | None = Field(
        default=None,
        ge=0,
        description="Delete backups older than this many days (0 = no age limit).",
    )
    max_dir_size_mb: int | None = Field(
        default=None,
        ge=0,
        description="Warn when the backup dir exceeds this size (0 = no limit).",
    )

    # ---- restore-from-prod ----
    path: ExpandedPath | None = Field(
        default=None,
        description="Project root (holds supabase/). Defaults to the discovered path.",
    )
    local_db_url: str = Field(
        default="postgresql://postgres:postgres@127.0.0.1:54322/postgres",
        description="Local Supabase Postgres connection string.",
    )
    prod_db_url_env: str | None = Field(
        default=None,
        description="NAME of the env var holding the prod DB URL (value never stored here).",
    )
    data_schemas: list[str] = Field(
        default_factory=lambda: ["public"],
        description="Schemas whose data is dumped from prod and loaded locally.",
    )
    exclude_user_patterns: list[str] = Field(
        default_factory=list,
        description="SQL LIKE patterns of usernames to skip during user sync.",
    )

    # ---- sync-users (Admin API) ----
    prod_api_url: str | None = Field(
        default=None,
        description="Prod Supabase API URL, e.g. https://<ref>.supabase.co.",
    )
    prod_service_key_env: str | None = Field(
        default=None,
        description="NAME of the env var holding the prod service-role key.",
    )
    local_api_url: str = Field(
        default="http://127.0.0.1:54321",
        description="Local Supabase API URL.",
    )
    local_service_key_env: str | None = Field(
        default=None,
        description="NAME of the env var holding the local service-role key.",
    )
    user_passwords: dict[str, str] = Field(
        default_factory=dict,
        description="email -> local password. The keys are the default sync target list.",
    )
    post_restore_cmd: str | None = Field(
        default=None,
        description=(
            "Shell command run (via bash -lc) in the project path after a successful "
            "restore-from-prod — e.g. reseed local dev users so the DB is usable in one step."
        ),
    )

    # ---- jt secrets pull (1Password materialization) ----
    secrets_vault: str | None = Field(
        default=None,
        description="1Password vault holding this project's secrets item (for `jt secrets pull`).",
    )
    secrets_item: str | None = Field(
        default=None,
        description=(
            "1Password item title, e.g. 'stk-prod'. Secret fields are addressed as "
            "op://<secrets_vault>/<secrets_item>/<field> per the field-per-secret convention."
        ),
    )
    secrets_env_file: ExpandedPath | None = Field(
        default=None,
        description=(
            "Where `jt secrets pull` writes resolved secrets "
            "(default ~/.config/janitor/<project>.env)."
        ),
    )


class SupabaseConfig(BaseModel):
    """Supabase project discovery, backup, and retention defaults."""

    search_paths: list[ExpandedPath] = Field(
        default_factory=lambda: [Path.home() / "gitrepos", Path.home() / "projects"],
        description="Directories scanned for Supabase projects.",
    )
    backup_dir: ExpandedPath = Field(
        default_factory=lambda: Path.home() / ".janitor" / "backups" / "supabase",
        description="Destination for timestamped backups.",
    )
    retention_count: int = Field(
        default=5,
        ge=0,
        description="Default backups to keep per project (0 = unlimited).",
    )
    retention_days: int = Field(
        default=0,
        ge=0,
        description="Default age limit in days for backups (0 = no age limit).",
    )
    max_dir_size_mb: int = Field(
        default=2000,
        ge=0,
        description="Default size ceiling per backup dir before warning (0 = no limit).",
    )
    role_passwords: dict[str, str] = Field(
        default_factory=lambda: dict(_DEFAULT_ROLE_PASSWORDS),
        description="Role -> password map for local user sync (DEV credentials only).",
    )
    projects: dict[str, SupabaseProjectConfig] = Field(
        default_factory=dict,
        description="Per-project overrides keyed by project name.",
    )

    def project(self, name: str) -> SupabaseProjectConfig:
        """Return the override block for ``name`` (empty defaults if absent)."""
        return self.projects.get(name, SupabaseProjectConfig())

    def resolved_backup_dir(self, name: str) -> Path:
        """Backup dir for ``name`` — per-project override else the shared dir."""
        override = self.project(name).backup_dir
        return (override or self.backup_dir).expanduser()

    def resolved_retention(self, name: str) -> tuple[int, int, int]:
        """Return ``(retention_count, retention_days, max_dir_size_mb)`` for ``name``.

        Per-project values win; ``None`` falls back to the shared defaults.
        """
        proj = self.project(name)
        count = self.retention_count if proj.retention_count is None else proj.retention_count
        days = self.retention_days if proj.retention_days is None else proj.retention_days
        max_mb = self.max_dir_size_mb if proj.max_dir_size_mb is None else proj.max_dir_size_mb
        return count, days, max_mb

    def resolved_prod_db_url(self, name: str) -> str | None:
        """Return the prod DB URL for ``name`` from its configured env var.

        Returns ``None`` when the project declares no ``prod_db_url_env`` or the
        named variable is unset in the environment.
        """
        env_name = self.project(name).prod_db_url_env
        if not env_name:
            return None
        return os.environ.get(env_name) or None

    def resolved_service_key(self, name: str, *, prod: bool) -> str | None:
        """Return the prod or local service-role key for ``name`` from its env var."""
        proj = self.project(name)
        env_name = proj.prod_service_key_env if prod else proj.local_service_key_env
        if not env_name:
            return None
        return os.environ.get(env_name) or None

    def op_secret_refs(self, name: str) -> list[tuple[str, str]]:
        """Return ``(env_var_name, op://…ref)`` pairs to materialize for ``name``.

        Uses the field-per-secret convention: the prod DB URL and prod
        service-role key resolve from the project's 1Password item
        (``op://<secrets_vault>/<secrets_item>/<field>``). Requires both
        ``secrets_vault`` and ``secrets_item``; returns ``[]`` otherwise. The
        local service-role key is intentionally excluded — it comes from
        ``supabase status``, not 1Password.
        """
        proj = self.project(name)
        if not proj.secrets_vault or not proj.secrets_item:
            return []
        base = f"op://{proj.secrets_vault}/{proj.secrets_item}"
        refs: list[tuple[str, str]] = []
        if proj.prod_db_url_env:
            refs.append((proj.prod_db_url_env, f"{base}/db_url"))
        if proj.prod_service_key_env:
            refs.append((proj.prod_service_key_env, f"{base}/service_role_key"))
        return refs

    def resolved_secrets_env_file(self, name: str) -> Path:
        """Path ``jt secrets pull`` writes to (default ~/.config/janitor/<name>.env)."""
        override = self.project(name).secrets_env_file
        if override is not None:
            return override.expanduser()
        return config_path().parent / f"{name}.env"

    def sync_targets(self, name: str) -> list[str]:
        """Default sync list = the emails named in the project's user_passwords."""
        return list(self.project(name).user_passwords.keys())

    def resolved_password(self, name: str, *, email: str, role: str | None) -> str:
        """Resolve a user's local password.

        Order: per-user (``user_passwords[email]``) → role map
        (``role_passwords[role]``) → ``role_passwords['default']`` → ``"fan123"``.
        """
        proj = self.project(name)
        if email in proj.user_passwords:
            return proj.user_passwords[email]
        if role and role in self.role_passwords:
            return self.role_passwords[role]
        return self.role_passwords.get("default", "fan123")


class GitConfig(BaseModel):
    """`jt git` — merged branch and worktree hygiene (SB-1580)."""

    roots: list[ExpandedPath] = Field(
        default_factory=lambda: [Path.home() / "gitrepos"],
        description="Directories whose immediate children are scanned for git repos.",
    )
    exclude_repos: list[str] = Field(
        default_factory=list,
        description="Repo folder names to skip entirely.",
    )
    protected_branches: list[str] = Field(
        default_factory=lambda: ["main", "master", "develop"],
        description="Never deleted, whatever their PR state.",
    )
    protected_paths: list[ExpandedPath] = Field(
        default_factory=list,
        description="Worktrees at or under these paths are never removed.",
    )
    artifacts: list[str] = Field(
        default_factory=lambda: [
            ".venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            ".mypy_cache",
            ".coverage",
            "htmlcov",
            "html-report",
            "test-results.json",
            "dist",
            "build",
        ],
        description=(
            "Untracked path names that are rebuildable build output, not work. A "
            "worktree whose only untracked files are these still counts as clean."
        ),
    )
    state_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / ".janitor" / "state" / "git-prune.json",
        description="Last real `jt git prune` run, read by `jt doctor`.",
    )
    log_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / "Library" / "Logs" / "janitor" / "git-prune.log",
        description="Where the scheduled run writes its output.",
    )
    schedule_hour: int = Field(default=3, ge=0, le=23, description="Daily run hour (local).")
    schedule_minute: int = Field(default=30, ge=0, le=59, description="Daily run minute.")
    stale_after_days: int = Field(
        default=3,
        ge=1,
        description="`jt doctor` warns when the last real prune is older than this.",
    )


class NotifyConfig(BaseModel):
    """Alerts through sb-notify (SB-1840): jt says what happened, sb-notify routes it."""

    enabled: bool = Field(default=True, description="Master switch for every `--notify`.")
    host: str | None = Field(
        default=None,
        description=(
            "Machine name in alert titles. Unset uses the hostname, which on a Mac is "
            "often whatever the router assigned (`Mac`)."
        ),
    )
    command: str = Field(
        default="sb-notify", description="The sb-notify executable, on PATH or absolute."
    )
    config_file: ExpandedPath | None = Field(
        default=None,
        description="Passed as `sb-notify --config`; unset uses sb-notify's own lookup.",
    )
    secret_refs: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Env var NAME -> `op://` reference, e.g. SB_NOTIFY_SLACK_ALERTS_WEBHOOK = "
            "'op://agents/sb-slack/alerts-webhook'. Read with `op read` at send time and "
            "given only to sb-notify's environment: never logged, never written to a plist."
        ),
    )
    op_token_file: ExpandedPath | None = Field(
        default=None,
        description=(
            "1Password service-account token file, used for `op read` when "
            "OP_SERVICE_ACCOUNT_TOKEN is unset. launchd jobs never load ~/.zshenv."
        ),
    )
    timeout_seconds: float = Field(
        default=60.0, gt=0, description="Upper bound on one sb-notify send."
    )
    rich_messages: bool = Field(
        default=True,
        description=(
            "Send a formatted message and buttons (needs sb-notify >= 0.9). An older "
            "sb-notify refuses the flags; jt then resends title + body (SB-2331)."
        ),
    )
    linear_team: str = Field(
        default="SB",
        description=(
            "Team key for the ticket jt files for a warn/error alert; empty turns tickets off."
        ),
    )
    linear_labels: list[str] = Field(
        default_factory=lambda: ["adhoc", "JT"],
        description="Labels the ticket link pre-fills (Linear ignores unknown ones).",
    )
    linear_estimate: int | None = Field(
        default=1, ge=0, description="Estimate the ticket gets; none to leave blank."
    )
    linear_file: bool = Field(
        default=True,
        description=(
            "File the ticket through Linear's API and link it in the alert (SB-2333). "
            "False, or any failure filing it, falls back to the pre-filled link button."
        ),
    )
    linear_key_ref: str = Field(
        default="op://agents/linear_api_key/password",
        description="`op://` reference to a Linear API key, read with `op read` at send time.",
    )
    linear_state_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / ".janitor" / "state" / "linear-tickets.json",
        description="Which open ticket belongs to which alert (kind + host -> issue id).",
    )


class DoctorConfig(BaseModel):
    """`jt doctor schedule`: run `jt doctor --notify` every few hours (SB-1840)."""

    schedule_every_hours: int = Field(
        default=4, ge=1, le=24, description="Hours between scheduled doctor runs."
    )
    log_file: ExpandedPath = Field(
        default_factory=lambda: Path.home() / "Library" / "Logs" / "janitor" / "doctor.log",
        description="Where the scheduled run writes its output.",
    )


class JanitorConfig(BaseSettings):
    """Top-level Janitor configuration.

    Environment variables use the ``JANITOR_`` prefix with ``__`` as the nested
    delimiter, e.g. ``JANITOR_DISK__TOP_N=50``.
    """

    model_config = SettingsConfigDict(
        env_prefix="JANITOR_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    dry_run: bool = Field(default=False, description="Preview actions without executing.")
    assume_yes: bool = Field(default=False, description="Skip confirmation prompts.")
    log_level: str = Field(default="INFO", description="structlog level: DEBUG..CRITICAL.")
    log_json: bool = Field(default=False, description="Emit logs as JSON instead of console.")

    docker: DockerConfig = Field(default_factory=DockerConfig)
    disk: DiskConfig = Field(default_factory=DiskConfig)
    k3s: K3sConfig = Field(default_factory=K3sConfig)
    logs: LogsConfig = Field(default_factory=LogsConfig)
    supabase: SupabaseConfig = Field(default_factory=SupabaseConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    doctor: DoctorConfig = Field(default_factory=DoctorConfig)

    #: TOML values seeded by :func:`load_config`. Class-level so the source
    #: callable below can read them without threading state through ``__init__``.
    _toml_values: dict[str, Any] = {}

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Order sources so env wins over the TOML file, which wins over defaults."""

        def toml_source() -> dict[str, Any]:
            return dict(cls._toml_values)

        return (init_settings, env_settings, dotenv_settings, toml_source, file_secret_settings)  # type: ignore[return-value]


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_config(path: Path | None = None) -> JanitorConfig:
    """Load configuration from disk, environment, and defaults.

    Args:
        path: Optional explicit config path. Defaults to :func:`config_path`.
    """
    resolved = path or config_path()
    # File values feed a dedicated source (lower priority than env) rather than
    # init kwargs, which would otherwise outrank environment variables.
    JanitorConfig._toml_values = _read_toml(resolved)
    try:
        return JanitorConfig()
    finally:
        JanitorConfig._toml_values = {}


@lru_cache(maxsize=1)
def get_config() -> JanitorConfig:
    """Return a cached configuration instance for the current process."""
    return load_config()
