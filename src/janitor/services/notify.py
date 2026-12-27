"""Alerts through sb-notify (SB-1840).

jt never talks to Slack. It runs ``sb-notify send`` with what happened, and
sb-notify's own config picks the channel, drops repeats and holds overnight
alerts. Two rules shape everything here:

* **A broken alert path never fails the job it reports on.** :meth:`Notifier.send`
  returns a :class:`NotifyResult`; it does not raise.
* **Secrets stay out of argv, logs and plists.** ``secret_refs`` are resolved with
  ``op read`` at send time and handed to sb-notify through its environment only.
"""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Sequence

from janitor.config import NotifyConfig
from janitor.logging import get_logger
from janitor.models.common import HealthStatus
from janitor.models.docker import DockerMaintainResult
from janitor.models.k3s import K3sMaintainResult
from janitor.models.notify import DoctorRow, NotifyEvent, NotifyOutcome, NotifyResult
from janitor.services.linear import (
    LinearError,
    LinearFiler,
    LinearTicket,
    Transport,
    http_transport,
)
from janitor.services.notify_format import (
    doctor_message,
    hint_for,
    linear_ticket_url,
    maintain_message,
    ticket_description,
    ticket_line,
)
from janitor.services.shell import ShellRunner, which
from janitor.utils.format import format_bytes

__all__ = ["SOURCE", "Notifier", "docker_maintain_event", "doctor_events", "maintain_event"]

logger = get_logger(__name__)

#: The ``--source`` every jt event carries; sb-notify routes on it.
SOURCE = "jt"

#: sb-notify's documented CLI exit codes (docs/design.md, "CLI exit codes").
_EXIT_CODES = {
    0: NotifyOutcome.SENT,
    1: NotifyOutcome.FAILED,
    2: NotifyOutcome.FAILED,
    3: NotifyOutcome.SUPPRESSED,
    4: NotifyOutcome.UNROUTED,
}

_LEVELS = {HealthStatus.WARN: "warn", HealthStatus.ERROR: "error"}

#: A row's heading when it has no label of its own ("Docker build cache · needs attention").
_STATUS_TEXT = {"warn": "needs attention", "error": "critical"}

#: sb-notify's usage-error exit: what an older version says to flags it lacks.
_EXIT_USAGE = 2

#: Levels whose alert gets a Linear ticket (filed, or a link to file one). A clean
#: run does not.
_TICKET_LEVELS = frozenset({"warn", "error", "critical"})


def _host() -> str:
    return socket.gethostname().split(".")[0]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def doctor_events(rows: Sequence[DoctorRow], *, host: str | None = None) -> list[NotifyEvent]:
    """One event per row that needs attention. OK and UNKNOWN rows stay quiet.

    UNKNOWN is not a warning in `jt doctor` (a laptop with no schedule is not
    unhealthy), so it is not one here either. The dedupe key carries the status,
    so a warning that becomes an error is news, while a standing warning is not.
    """
    where = host or _host()
    events = []
    for row in rows:
        level = _LEVELS.get(row.status)
        if level is None:
            continue
        slug = _slug(row.name)
        status_text = row.label or _STATUS_TEXT[level]
        events.append(
            NotifyEvent(
                level=level,
                kind=f"jt.doctor.{slug}",
                title=f"{row.name} {row.label or row.status.value} on {where}",
                body=row.detail,
                dedupe_key=f"jt:doctor:{where}:{slug}:{row.status.value}",
                message=doctor_message(
                    name=row.name,
                    slug=slug,
                    level=level,
                    status_text=status_text,
                    detail=row.detail,
                    label=row.label,
                    host=where,
                ),
                hint=hint_for(slug, row.detail),
            )
        )
    return events


def maintain_event(
    result: K3sMaintainResult,
    summary: str,
    *,
    host: str | None = None,
    log_file: str | None = None,
) -> NotifyEvent:
    """The event for one `jt k3s maintain` run: ``error`` on any failure, else ``info``."""
    where = host or _host()
    freed = result.image_bytes + result.build_cache_freed
    message = maintain_message(
        what="k3s upkeep",
        icon="☸️",
        host=where,
        freed=format_bytes(freed) if freed else None,
        summary=summary,
        failures=result.failures,
        extra=result.trim,
        log_file=log_file,
    )
    if result.failures:
        return NotifyEvent(
            level="error",
            kind="jt.k3s.maintain",
            title=f"k3s maintain failed on {where}: {len(result.failures)} failure(s)",
            body="\n".join([*result.failures, "", summary]),
            dedupe_key=f"jt:k3s-maintain:{where}:failed",
            message=message,
            hint=f"tail -50 {log_file}" if log_file else None,
        )
    body = summary + (f"\n{result.trim}" if result.trim else "")
    return NotifyEvent(
        level="info",
        kind="jt.k3s.maintain",
        title=f"k3s maintain ok on {where}",
        body=body,
        message=message,
    )


def docker_maintain_event(
    result: DockerMaintainResult,
    summary: str,
    *,
    host: str | None = None,
    log_file: str | None = None,
) -> NotifyEvent:
    """The event for one `jt docker maintain` run: ``error`` on any failure, else ``info``."""
    where = host or _host()
    message = maintain_message(
        what="Docker cleanup",
        icon="🐳",
        host=where,
        freed=format_bytes(result.freed) if result.freed else None,
        summary=summary,
        failures=result.failures,
        log_file=log_file,
    )
    if result.failures:
        return NotifyEvent(
            level="error",
            kind="jt.docker.maintain",
            title=f"docker maintain failed on {where}: {len(result.failures)} failure(s)",
            body="\n".join([*result.failures, "", summary]),
            dedupe_key=f"jt:docker-maintain:{where}:failed",
            message=message,
            hint=f"tail -50 {log_file}" if log_file else None,
        )
    return NotifyEvent(
        level="info",
        kind="jt.docker.maintain",
        title=f"docker maintain ok on {where}",
        body=summary,
        message=message,
    )


class Notifier:
    """Send :class:`NotifyEvent` through the sb-notify CLI."""

    def __init__(
        self,
        runner: ShellRunner,
        config: NotifyConfig,
        *,
        linear_transport: Transport | None = None,
    ) -> None:
        self.runner = runner
        self.config = config
        #: Tests pass a fake; unset, the API key is read with `op read` per send.
        self.linear_transport = linear_transport

    def send(self, event: NotifyEvent) -> NotifyResult:
        """Send one event. Never raises; the outcome says what happened."""
        if not self.config.enabled:
            return NotifyResult(event=event, outcome=NotifyOutcome.SKIPPED, detail="disabled")
        if self.runner.dry_run:
            return NotifyResult(event=event, outcome=NotifyOutcome.SKIPPED, detail="dry run")
        executable = which(self.config.command)
        if executable is None:
            return NotifyResult(
                event=event,
                outcome=NotifyOutcome.UNAVAILABLE,
                detail=f"`{self.config.command}` not on PATH",
            )
        try:
            env = self._secrets()
        except RuntimeError as exc:
            return NotifyResult(event=event, outcome=NotifyOutcome.FAILED, detail=str(exc))

        ticket = self._ticket(event)
        plain = self._command(executable, event, ticket)
        rich = self._rich_flags(event, ticket)
        result = self.runner.run(
            plain + rich,
            mutating=True,
            timeout=self.config.timeout_seconds,
            env=env or None,
        )
        if rich and result.returncode == _EXIT_USAGE:
            # An sb-notify older than 0.9 refuses --message/--button. The alert
            # matters more than its looks: resend it plain (SB-2331).
            logger.info("notify.fallback_plain", kind=event.kind)
            result = self.runner.run(
                plain, mutating=True, timeout=self.config.timeout_seconds, env=env or None
            )
        outcome = _EXIT_CODES.get(result.returncode, NotifyOutcome.FAILED)
        if result.returncode == 127:
            outcome = NotifyOutcome.UNAVAILABLE
        lines = (result.stderr.strip() or result.stdout.strip()).splitlines()
        detail = lines[-1] if lines else ""
        logger.info("notify.send", kind=event.kind, level=event.level, outcome=outcome.value)
        return NotifyResult(event=event, outcome=outcome, detail=detail)

    def _command(
        self, executable: str, event: NotifyEvent, ticket: LinearTicket | None = None
    ) -> list[str]:
        """`sb-notify send` with title + body: what every sb-notify version takes."""
        command = [
            executable,
            "send",
            "--source",
            SOURCE,
            "--level",
            event.level,
            "--kind",
            event.kind,
            "--title",
            event.title,
        ]
        body = event.body
        if ticket is not None:
            body = f"{body}\n\nLinear: {ticket.identifier} {ticket.url}".strip()
        if body:
            command += ["--body", body]
        if event.dedupe_key:
            command += ["--dedupe-key", event.dedupe_key]
        if self.config.config_file is not None:
            command += ["--config", str(self.config.config_file)]
        return command

    def _ticket_wanted(self, event: NotifyEvent) -> bool:
        return bool(self.config.linear_team) and event.level in _TICKET_LEVELS

    def _ticket(self, event: NotifyEvent) -> LinearTicket | None:
        """File (or find open) this alert's Linear ticket; None when off or it failed.

        A failure is logged and never raised: the alert goes out regardless, with
        the pre-filled link in place of the ticket.
        """
        if not (self.config.linear_file and self._ticket_wanted(event)):
            return None
        host = self.config.host or _host()
        try:
            transport = self.linear_transport or http_transport(
                self._op_read("Linear API key", self.config.linear_key_ref)
            )
            filer = LinearFiler(
                transport,
                team=self.config.linear_team,
                labels=self.config.linear_labels,
                estimate=self.config.linear_estimate,
                state_file=self.config.linear_state_file,
            )
            return filer.ticket_for(
                f"{event.kind}:{host}",
                title=event.title,
                description=ticket_description(
                    body=event.body, kind=event.kind, host=host, hint=event.hint
                ),
            )
        except (LinearError, RuntimeError, OSError) as exc:
            logger.warning("linear.file_failed", kind=event.kind, error=str(exc))
            return None

    def _rich_flags(self, event: NotifyEvent, ticket: LinearTicket | None = None) -> list[str]:
        """The formatted message and buttons (sb-notify >= 0.9), or nothing."""
        if not self.config.rich_messages or not event.message:
            return []
        if ticket is not None:
            line = ticket_line(ticket.identifier, ticket.url, reused=ticket.reused)
            return [
                "--message",
                f"{event.message}\n{line}",
                "--message-format",
                "html",
                "--button",
                f"🎫 Open {ticket.identifier}={ticket.url}",
            ]
        flags = ["--message", event.message, "--message-format", "html"]
        if self._ticket_wanted(event):
            url = linear_ticket_url(
                team=self.config.linear_team,
                title=event.title,
                body=event.body,
                kind=event.kind,
                host=self.config.host or _host(),
                hint=event.hint,
                labels=self.config.linear_labels,
                estimate=self.config.linear_estimate,
            )
            flags += ["--button", f"📋 Create Linear ticket={url}"]
        return flags

    def _secrets(self) -> dict[str, str]:
        """Resolve ``secret_refs`` with ``op read``. Raises RuntimeError naming the var."""
        return {name: self._op_read(name, ref) for name, ref in self.config.secret_refs.items()}

    def _op_env(self) -> dict[str, str]:
        """The environment `op` needs: the service-account token from its file, if any."""
        op_env: dict[str, str] = {}
        token_file = self.config.op_token_file
        if not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") and token_file is not None:
            try:
                token = token_file.read_text().strip()
            except OSError as exc:
                raise RuntimeError(f"cannot read op token file {token_file}: {exc}") from exc
            if token:
                op_env["OP_SERVICE_ACCOUNT_TOKEN"] = token
        return op_env

    def _op_read(self, name: str, ref: str) -> str:
        """One `op read`. Raises RuntimeError naming ``name``, never the value."""
        env = self._op_env()
        result = self.runner.run(["op", "read", ref], timeout=30, env=env or None)
        value = result.stdout.strip()
        if not result.ok or not value:
            # stderr from `op` names the reference, never the value.
            reason = result.stderr.strip().splitlines()[-1:] or ["empty value"]
            raise RuntimeError(f"op read failed for {name}: {reason[0]}")
        return value
