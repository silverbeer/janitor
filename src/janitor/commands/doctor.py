"""``jt doctor`` — system health summary, optionally reported through sb-notify."""

from __future__ import annotations

import sys

import typer
from rich.panel import Panel
from rich.table import Table

from janitor.commands._notify import send_all
from janitor.context import AppState
from janitor.models.common import HealthStatus
from janitor.models.notify import DoctorRow
from janitor.services.disk import DiskService
from janitor.services.docker import DockerService
from janitor.services.git import last_run_age_days, load_result
from janitor.services.k3s import K3sService, last_maintain_age_days, load_maintain_result
from janitor.services.notify import doctor_events
from janitor.services.schedule import LaunchAgent, build_plist
from janitor.services.shell import which
from janitor.services.system import SystemService
from janitor.utils.console import console
from janitor.utils.format import format_bytes

__all__ = ["app"]

app = typer.Typer(invoke_without_command=True, help="Run a full system health check.")
schedule_app = typer.Typer(
    no_args_is_help=True, help="Run `jt doctor --notify` every few hours via launchd."
)
app.add_typer(schedule_app, name="schedule")

LAUNCHD_LABEL = "com.silverbeer.janitor.doctor"

_SEVERITY = {
    HealthStatus.UNKNOWN: 0,
    HealthStatus.OK: 0,
    HealthStatus.WARN: 1,
    HealthStatus.ERROR: 2,
}


def _worst(rows: list[DoctorRow]) -> HealthStatus:
    """The verdict. UNKNOWN never raises it: an unscheduled laptop is not unhealthy."""
    worst = HealthStatus.OK
    for row in rows:
        if _SEVERITY[row.status] > _SEVERITY[worst]:
            worst = row.status
    return worst


@app.callback()
def doctor(
    ctx: typer.Context,
    notify: bool = typer.Option(
        False,
        "--notify",
        help="Send each row that needs attention through sb-notify (one event per row).",
    ),
) -> None:
    """Run a full system health check and print a Rich summary."""
    if ctx.invoked_subcommand is not None:
        return
    state: AppState = ctx.obj
    rows = _collect(state)

    table = Table(title="Janitor Doctor", title_style="heading", expand=True)
    table.add_column("Component", style="bold")
    table.add_column("Status", justify="center")
    table.add_column("Version / Detail", style="muted")
    for row in rows:
        cell = row.label or f"{row.status.icon} {row.status.value}"
        table.add_row(row.name, f"[{row.status.style}]{cell}[/]", row.detail)
    console.print(table)

    worst = _worst(rows)
    summary = {
        HealthStatus.OK: "[ok]All systems healthy.[/]",
        HealthStatus.WARN: "[warn]Some components need attention.[/]",
        HealthStatus.ERROR: "[err]Critical issues detected.[/]",
    }[worst]
    console.print(Panel(summary, border_style=worst.style, title="Summary"))
    if notify:
        send_all(state, doctor_events(rows, host=state.config.notify.host))


def _collect(state: AppState) -> list[DoctorRow]:
    """Every doctor row. The table, the verdict and `--notify` all read this list."""
    system = SystemService(runner=state.runner)
    disk = DiskService()
    disk_config = state.config.disk

    with console.status("[info]Running health checks...", spinner="dots"):
        checks = system.all_checks()
        usage = disk.usage()

    rows = [
        DoctorRow(name=check.name, status=check.status, detail=check.version or check.detail or "")
        for check in checks
    ]

    # The row and the verdict read the same classification. They used not to:
    # the row went red at >=90% while the summary still said "All systems
    # healthy", so a machine at 97.9% reported as fine (SB-861).
    disk_health = usage.health(
        warn_percent=disk_config.warn_percent,
        error_percent=disk_config.error_percent,
    )
    rows.append(
        DoctorRow(
            name="Disk (/)",
            status=disk_health,
            label=f"{usage.percent_used}% used",
            detail=f"{format_bytes(usage.free)} free of {format_bytes(usage.total)}",
        )
    )

    # Rust build output (SB-2064): cargo never shrinks target/, and one repo's
    # reached 46 GB unseen. No row on a machine with no Rust repos.
    if disk_config.cargo_warn_gb > 0:
        targets = disk.cargo_targets(disk_config.cargo_roots)
        if targets:
            limit = int(disk_config.cargo_warn_gb * 1024**3)
            over = [t for t in targets if t.size > limit]
            total = sum(t.size for t in targets)
            if over:
                biggest = over[0]
                cargo_detail = (
                    f"{biggest.path.parent.name}/target is {format_bytes(biggest.size)}"
                    + (f" (+{len(over) - 1} more over limit)" if len(over) > 1 else "")
                    + " — `jt disk cargo-clean`"
                )
            else:
                cargo_detail = f"{len(targets)} target/ dir(s), {format_bytes(total)} in all"
            rows.append(
                DoctorRow(
                    name="Rust build output",
                    status=HealthStatus.WARN if over else HealthStatus.OK,
                    detail=cargo_detail,
                )
            )

    # Git hygiene (SB-1580): read the last scheduled run, never scan here —
    # doctor stays fast and offline.
    git_cfg = state.config.git
    age = last_run_age_days(git_cfg.state_file)
    last = load_result(git_cfg.state_file)
    if age is None or last is None:
        # Unknown, not a warning: a machine that never scheduled it (a laptop)
        # is not unhealthy, and the verdict should not say so.
        git_health = HealthStatus.UNKNOWN
        git_detail = "no recorded prune — `jt git schedule install`"
    else:
        stale = age > git_cfg.stale_after_days
        git_health = HealthStatus.WARN if stale or last.failures else HealthStatus.OK
        git_detail = (
            f"last prune {age:.1f}d ago: {len(last.branches_deleted)} branch(es), "
            f"{len(last.worktrees_removed)} worktree(s) removed; {len(last.review)} to review"
            + (f"; {len(last.failures)} failure(s)" if last.failures else "")
        )
    rows.append(DoctorRow(name="Git hygiene", status=git_health, detail=git_detail))

    # Docker build cache (SB-2305): one busy day of builds added ~19 GB, and the
    # only alert was the generic disk row. No row when Docker is not running.
    docker_ok = any(c.name == "Docker" and c.status is HealthStatus.OK for c in checks)
    warn_gb = state.config.docker.build_cache_warn_gb
    if docker_ok and warn_gb > 0:
        record = DockerService(runner=state.runner).usage().record("Build Cache")
        if record is not None:
            cache_over = record.size > int(warn_gb * 1024**3)
            rows.append(
                DoctorRow(
                    name="Docker build cache",
                    status=HealthStatus.WARN if cache_over else HealthStatus.OK,
                    detail=f"{format_bytes(record.size)}"
                    + (" — `jt --yes docker maintain`" if cache_over else ""),
                )
            )

    # k3s build cache (SB-1631): BuildKit layers from local builds live outside
    # the CRI, so image pruning never sees them; 54 GB filled the disk unseen.
    k3s = K3sService(runner=state.runner, config=state.config.k3s)
    if k3s.buildkit_addr is not None:
        cache = k3s.build_cache()
        limit = int(state.config.k3s.build_cache_warn_gb * 1024**3)
        if cache is None:
            cache_health = HealthStatus.UNKNOWN
            cache_detail = "buildkitd unreachable (VM stopped?)"
        else:
            cache_health = HealthStatus.WARN if cache.reclaimable > limit else HealthStatus.OK
            cache_detail = f"{format_bytes(cache.reclaimable)} reclaimable" + (
                " — `jt --yes k3s prune && jt --yes k3s trim`"
                if cache_health is HealthStatus.WARN
                else ""
            )
        rows.append(DoctorRow(name="k3s build cache", status=cache_health, detail=cache_detail))

        # Weekly schedule (SB-1632): read the last recorded run, like git hygiene.
        k3s_cfg = state.config.k3s
        m_age = last_maintain_age_days(k3s_cfg.state_file)
        m_last = load_maintain_result(k3s_cfg.state_file)
        if m_age is None or m_last is None:
            m_health = HealthStatus.UNKNOWN
            m_detail = "no recorded run — `jt k3s schedule install`"
        else:
            m_stale = m_age > k3s_cfg.stale_days
            m_health = HealthStatus.WARN if m_stale or m_last.failures else HealthStatus.OK
            m_detail = f"last run {m_age:.1f}d ago: " + (
                f"{len(m_last.failures)} failure(s) — see {k3s_cfg.log_file}"
                if m_last.failures
                else f"{format_bytes(m_last.build_cache_freed)} build cache freed"
            )
        rows.append(DoctorRow(name="k3s upkeep", status=m_health, detail=m_detail))

    # k3s version drift (SB-1833): local sat on 1.32 while prod moved to 1.36.
    # Only with kubectl installed; unknown (unset / unreachable) never warns.
    version = k3s.version_check()
    if version is not None:
        rows.append(DoctorRow(name="k3s version", status=version.status, detail=version.detail))
    return rows


# ---------------------------------------------------------------- schedule


def _when(state: AppState) -> str:
    return f"every {state.config.doctor.schedule_every_hours}h"


@schedule_app.command("install")
def schedule_install(ctx: typer.Context) -> None:
    """Install (or refresh) the `jt doctor --notify` LaunchAgent."""
    state: AppState = ctx.obj
    cfg = state.config.doctor
    if sys.platform != "darwin":
        console.print("[err]launchd scheduling is macOS-only.[/]")
        raise typer.Exit(code=1)
    jt = which("jt")
    if jt is None:
        console.print("[err]`jt` is not on PATH — install it with `uv tool install` first.[/]")
        raise typer.Exit(code=1)
    agent = LaunchAgent(state.runner, LAUNCHD_LABEL)
    plist = build_plist(
        label=LAUNCHD_LABEL,
        program=[jt, "doctor", "--notify"],
        every_seconds=cfg.schedule_every_hours * 3600,
        log_file=cfg.log_file,
    )
    if not agent.install(plist, log_file=cfg.log_file):
        console.print("[err]launchctl refused the job — see `launchctl print`.[/]")
        raise typer.Exit(code=1)
    console.print(
        f"[ok]Scheduled {_when(state)}.[/] [muted]{agent.plist_path} → log {cfg.log_file}[/muted]"
    )


@schedule_app.command("status")
def schedule_status(ctx: typer.Context) -> None:
    """Show whether the job is loaded."""
    state: AppState = ctx.obj
    agent = LaunchAgent(state.runner, LAUNCHD_LABEL)
    loaded = agent.loaded()
    console.print(
        f"LaunchAgent: {'[ok]loaded[/]' if loaded else '[warn]not loaded[/]'} "
        f"[muted]({agent.plist_path})[/muted]"
    )
    console.print(f"Runs {_when(state)}; log {state.config.doctor.log_file}")


@schedule_app.command("uninstall")
def schedule_uninstall(ctx: typer.Context) -> None:
    """Remove the LaunchAgent."""
    state: AppState = ctx.obj
    removed = LaunchAgent(state.runner, LAUNCHD_LABEL).uninstall()
    console.print("[ok]Removed.[/]" if removed else "[muted]Nothing was installed.[/muted]")
