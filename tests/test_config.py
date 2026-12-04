"""Tests for configuration loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from janitor.config import JanitorConfig, config_path, load_config


def test_defaults() -> None:
    config = JanitorConfig()
    assert config.dry_run is False
    assert config.assume_yes is False
    assert config.disk.top_n == 20
    assert config.logs.max_age_days == 30


def test_config_path_uses_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg")
    assert config_path() == Path("/tmp/xdg/janitor/config.toml")


def test_config_path_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert config_path() == Path.home() / ".config" / "janitor" / "config.toml"


def test_load_from_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JANITOR_DRY_RUN", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "dry_run = true\n[disk]\ntop_n = 99\nmin_size_mb = 5\n",
        encoding="utf-8",
    )
    config = load_config(cfg)
    assert config.dry_run is True
    assert config.disk.top_n == 99
    assert config.disk.min_size_mb == 5


def test_env_overrides_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text("[disk]\ntop_n = 10\n", encoding="utf-8")
    monkeypatch.setenv("JANITOR_DISK__TOP_N", "42")
    config = load_config(cfg)
    assert config.disk.top_n == 42


def test_load_missing_file_returns_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "nope.toml")
    assert config.disk.top_n == 20


def test_tilde_paths_expanded_on_load(tmp_path: Path) -> None:
    # Regression: `~` in path fields must expand at load time. Otherwise
    # Path("~/gitrepos").is_dir() is always False and discovery/scans silently
    # find nothing.
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[disk]\nscan_paths = ['~/code']\n"
        "[logs]\npaths = ['~/Library/Logs']\n"
        "[supabase]\nsearch_paths = ['~/gitrepos']\nbackup_dir = '~/backups'\n"
        "[supabase.projects.stk]\npath = '~/gitrepos/myrunstreak.run'\n"
        "secrets_env_file = '~/.config/janitor/stk.env'\n",
        encoding="utf-8",
    )
    config = load_config(cfg)
    home = Path.home()
    assert config.disk.scan_paths == [home / "code"]
    assert config.logs.paths == [home / "Library" / "Logs"]
    assert config.supabase.search_paths == [home / "gitrepos"]
    assert config.supabase.backup_dir == home / "backups"
    assert config.supabase.project("stk").path == home / "gitrepos" / "myrunstreak.run"
    assert (
        config.supabase.project("stk").secrets_env_file == home / ".config" / "janitor" / "stk.env"
    )
    # no literal "~" survives anywhere
    assert not any("~" in str(p) for p in config.supabase.search_paths)


def test_supabase_retention_defaults() -> None:
    sb = JanitorConfig().supabase
    assert sb.resolved_retention("anything") == (5, 0, 2000)
    assert sb.resolved_backup_dir("anything") == sb.backup_dir.expanduser()


def test_supabase_per_project_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[supabase]\n"
        "retention_count = 5\n"
        "[supabase.projects.mt]\n"
        'backup_dir = "/tmp/mt-backups"\n'
        "retention_count = 3\n"
        "max_dir_size_mb = 500\n",
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    # Per-project override wins; unset retention_days falls back to the default.
    assert sb.resolved_retention("mt") == (3, 0, 500)
    assert sb.resolved_backup_dir("mt") == Path("/tmp/mt-backups")
    # A project with no override block uses the shared defaults.
    assert sb.resolved_retention("other") == (5, 0, 2000)


def test_supabase_resolved_prod_db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[supabase.projects.stk]\nprod_db_url_env = 'STK_PROD_DB_URL'\n",
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    monkeypatch.delenv("STK_PROD_DB_URL", raising=False)
    assert sb.resolved_prod_db_url("stk") is None  # env unset
    monkeypatch.setenv("STK_PROD_DB_URL", "postgresql://u:p@prod/db")
    assert sb.resolved_prod_db_url("stk") == "postgresql://u:p@prod/db"
    # Project without prod_db_url_env configured -> None.
    assert sb.resolved_prod_db_url("other") is None


def test_supabase_op_secret_refs(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[supabase.projects.stk]\n"
        "secrets_vault = 'Private'\n"
        "secrets_item = 'stk-prod'\n"
        "prod_db_url_env = 'STK_PROD_DATABASE_URL'\n"
        "prod_service_key_env = 'STK_PROD_SERVICE_ROLE_KEY'\n",
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    assert sb.op_secret_refs("stk") == [
        ("STK_PROD_DATABASE_URL", "op://Private/stk-prod/db_url"),
        ("STK_PROD_SERVICE_ROLE_KEY", "op://Private/stk-prod/service_role_key"),
    ]


def test_supabase_op_secret_refs_requires_vault_and_item(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        # item set but vault missing -> no refs
        "[supabase.projects.stk]\n"
        "secrets_item = 'stk-prod'\n"
        "prod_db_url_env = 'STK_PROD_DATABASE_URL'\n",
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    assert sb.op_secret_refs("stk") == []
    assert sb.op_secret_refs("unknown") == []


def test_supabase_resolved_secrets_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg")
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[supabase.projects.stk]\nsecrets_item = 'stk-prod'\n"
        "[supabase.projects.mt]\nsecrets_env_file = '~/custom/mt.env'\n",
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    # default: alongside the config file, named <project>.env
    assert sb.resolved_secrets_env_file("stk") == Path("/tmp/xdg/janitor/stk.env")
    # explicit override, expanduser applied
    assert sb.resolved_secrets_env_file("mt") == Path.home() / "custom" / "mt.env"


def test_supabase_resolved_password(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[supabase.role_passwords]\n"
        'admin = "admin123"\n'
        'default = "fan123"\n'
        "[supabase.projects.stk.user_passwords]\n"
        '"owner@x.com" = "letmein"\n',
        encoding="utf-8",
    )
    sb = load_config(cfg).supabase
    # per-user wins
    assert sb.resolved_password("stk", email="owner@x.com", role="admin") == "letmein"
    # role map next
    assert sb.resolved_password("stk", email="someone@x.com", role="admin") == "admin123"
    # default fallback
    assert sb.resolved_password("stk", email="someone@x.com", role=None) == "fan123"
    # sync targets = user_passwords keys
    assert sb.sync_targets("stk") == ["owner@x.com"]


def test_k3s_stale_days_follows_the_cadence() -> None:
    """SB-1990: a daily maintain job three days silent is stale; a weekly one is not."""
    from janitor.config import K3sConfig

    assert K3sConfig().stale_days == 10
    assert K3sConfig(schedule_daily=True).stale_days == 2
    assert K3sConfig(schedule_daily=True, stale_after_days=1).stale_days == 1
