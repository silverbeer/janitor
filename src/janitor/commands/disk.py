"""``jt disk`` — disk usage and large file discovery."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from janitor.context import AppState
from janitor.services.disk import DiskService, without_nested
from janitor.services.shell import which
from janitor.utils.console import console
from janitor.utils.format import format_bytes
from janitor.utils.prompt import confirm

app = typer.Typer(no_args_is_help=True, help="Disk usage analysis and reclamation.")


@app.command()
def usage(
    ctx: typer.Context,
    path: Path = typer.Argument(Path("/"), help="Filesystem path to inspect."),
) -> None:
    """Show filesystem utilization for a mount point."""
    service = DiskService()
    info = service.usage(path)
    bar_style = "err" if info.percent_used >= 90 else "warn" if info.percent_used >= 75 else "ok"
    table = Table(title=f"Disk Usage — {info.path}", title_style="heading")
    table.add_column("Total", justify="right")
    table.add_column("Used", justify="right")
    table.add_column("Free", justify="right")
    table.add_column("Used %", justify="right")
    table.add_row(
        format_bytes(info.total),
        format_bytes(info.used),
        format_bytes(info.free),
        f"[{bar_style}]{info.percent_used}%[/]",
    )
    console.print(table)


@app.command("largest-files")
def largest_files(
    ctx: typer.Context,
    path: list[Path] = typer.Argument(None, help="Roots to scan (defaults to config)."),
    top: int = typer.Option(20, "--top", "-n", help="Number of entries to show."),
) -> None:
    """List the largest files under the given roots."""
    state: AppState = ctx.obj
    roots = list(path) if path else state.config.disk.scan_paths
    service = DiskService()
    min_size = state.config.disk.min_size_mb * 1024 * 1024
    with console.status("[info]Scanning for large files...", spinner="dots"):
        entries = service.largest_files(roots, top_n=top, min_size=min_size)
    _render_entries("Largest Files", entries)


@app.command("largest-dirs")
def largest_dirs(
    ctx: typer.Context,
    path: list[Path] = typer.Argument(None, help="Roots to scan (defaults to config)."),
    top: int = typer.Option(20, "--top", "-n", help="Number of entries to show."),
) -> None:
    """List the largest immediate subdirectories under the given roots."""
    state: AppState = ctx.obj
    roots = list(path) if path else state.config.disk.scan_paths
    service = DiskService()
    min_size = state.config.disk.min_size_mb * 1024 * 1024
    with console.status("[info]Measuring directory sizes...", spinner="dots"):
        entries = service.largest_dirs(roots, top_n=top, min_size=min_size)
    _render_entries("Largest Directories", entries)


@app.command()
def reclaim(
    ctx: typer.Context,
    path: list[Path] = typer.Argument(None, help="Roots to scan (defaults to config)."),
) -> None:
    """Highlight common space offenders (caches, node_modules, build artifacts)."""
    state: AppState = ctx.obj
    roots = list(path) if path else state.config.disk.scan_paths
    service = DiskService()
    min_size = state.config.disk.min_size_mb * 1024 * 1024
    with console.status("[info]Hunting for reclaimable directories...", spinner="dots"):
        entries = service.largest_dirs(roots, top_n=100, min_size=min_size)
        # Known locations a top-level scan cannot see (SB-1992). Only with the
        # default roots: an explicit path means "look here", not "look at ~".
        known = [] if path else service.known_offenders(Path.home(), min_size=min_size)
        # Rust target/ dirs sit one level below the repo roots, out of reach of
        # a scan of ~'s children (SB-2064). An explicit path is checked itself.
        cargo_roots = list(path) if path else state.config.disk.cargo_roots
        known += service.cargo_targets(cargo_roots, min_size=min_size)
    seen = {e.path for e in known}
    offenders = known + [e for e in entries if e.category and e.path not in seen]
    offenders.sort(key=lambda e: e.size, reverse=True)
    if not offenders:
        console.print("[ok]No common offenders found above the size threshold.[/]")
        return
    total = sum(e.size for e in without_nested(offenders))
    _render_entries("Reclaimable Offenders", offenders[:25])
    console.print(f"[accent]Total in flagged directories:[/] {format_bytes(total)}")
    console.print(
        "[muted]Review carefully before deleting — Janitor will not auto-remove these.[/muted]"
    )


@app.command("cargo-clean")
def cargo_clean(
    ctx: typer.Context,
    path: list[Path] = typer.Argument(
        None, help="Repo, or folder of repos, to check (defaults to disk.cargo_roots)."
    ),
    min_gb: float | None = typer.Option(
        None, "--min-gb", help="Skip target/ dirs smaller than this (default from config)."
    ),
) -> None:
    """Run `cargo clean` in every Rust repo whose target/ is over the threshold."""
    state: AppState = ctx.obj
    roots = list(path) if path else state.config.disk.cargo_roots
    threshold = state.config.disk.cargo_clean_min_gb if min_gb is None else min_gb
    service = DiskService(runner=state.runner)
    with console.status("[info]Measuring Rust target/ dirs...", spinner="dots"):
        targets = service.cargo_targets(roots, min_size=int(threshold * 1024**3))
    if not targets:
        console.print(f"[ok]No Rust target/ dir over {threshold:g} GB.[/]")
        return
    _render_entries("Rust build output", targets)
    total = sum(t.size for t in targets)
    if which("cargo") is None:
        console.print("[err]`cargo` is not on PATH — nothing cleaned.[/]")
        raise typer.Exit(code=1)
    question = f"Run `cargo clean` in {len(targets)} repo(s), freeing {format_bytes(total)}?"
    if not state.dry_run and not confirm(question, assume_yes=state.assume_yes):
        console.print("[muted]Aborted.[/muted]")
        raise typer.Exit(code=1)
    failed = 0
    freed = 0
    for target in targets:
        result = service.cargo_clean(target)
        repo = target.path.parent.name
        if not result.ok:
            failed += 1
            console.print(f"[err]✗ {repo}:[/] {result.error}")
            continue
        freed += result.freed
        verb = "would free" if result.dry_run else "freed"
        console.print(f"[ok]✓ {repo}[/] {verb} {format_bytes(result.freed)}")
    verb = "Would free" if state.dry_run else "Freed"
    console.print(f"[accent]{verb}:[/] {format_bytes(freed)}")
    if failed:
        raise typer.Exit(code=1)


def _render_entries(title: str, entries: list) -> None:  # type: ignore[type-arg]
    table = Table(title=title, title_style="heading", expand=True)
    table.add_column("Size", justify="right", style="accent")
    table.add_column("Category", style="warn")
    table.add_column("Path")
    hints = any(getattr(e, "hint", None) for e in entries)
    if hints:
        table.add_column("What to do", style="muted")
    if not entries:
        console.print(f"[muted]No entries found for {title.lower()}.[/muted]")
        return
    for entry in entries:
        row = [format_bytes(entry.size), entry.category or "", str(entry.path)]
        if hints:
            row.append(entry.hint or "")
        table.add_row(*row)
    console.print(table)
