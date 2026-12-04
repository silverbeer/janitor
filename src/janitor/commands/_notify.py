"""Shared rendering for `--notify` (SB-1840)."""

from __future__ import annotations

from collections.abc import Sequence

from janitor.context import AppState
from janitor.models.notify import NotifyEvent, NotifyOutcome
from janitor.services.notify import Notifier
from janitor.utils.console import console, err_console

__all__ = ["send_all"]


def send_all(state: AppState, events: Sequence[NotifyEvent]) -> None:
    """Send each event and print one line per outcome. Never changes the exit code."""
    if not events:
        console.print("[muted]Notify: nothing to report.[/muted]")
        return
    notifier = Notifier(state.runner, state.config.notify)
    for event in events:
        result = notifier.send(event)
        line = f"Notify {result.outcome.value}: {event.title}" + (
            f" ({result.detail})" if result.detail else ""
        )
        if result.ok or result.outcome is NotifyOutcome.UNAVAILABLE:
            console.print(f"[muted]{line}[/muted]")
        else:
            err_console.print(f"[warn]{line}[/]")
