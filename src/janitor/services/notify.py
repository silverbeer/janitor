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
from janitor.services.shell import ShellRunner, which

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
        events.append(
            NotifyEvent(
                level=level,
                kind=f"jt.doctor.{slug}",
                title=f"{row.name} {row.label or row.status.value} on {where}",
                body=row.detail,
                dedupe_key=f"jt:doctor:{where}:{slug}:{row.status.value}",
            )
        )
    return events


def maintain_event(
    result: K3sMaintainResult, summary: str, *, host: str | None = None
) -> NotifyEvent:
    """The event for one `jt k3s maintain` run: ``error`` on any failure, else ``info``."""
    where = host or _host()
    if result.failures:
        return NotifyEvent(
            level="error",
            kind="jt.k3s.maintain",
            title=f"k3s maintain failed on {where}: {len(result.failures)} failure(s)",
            body="\n".join([*result.failures, "", summary]),
            dedupe_key=f"jt:k3s-maintain:{where}:failed",
        )
    body = summary + (f"\n{result.trim}" if result.trim else "")
    return NotifyEvent(
        level="info",
        kind="jt.k3s.maintain",
        title=f"k3s maintain ok on {where}",
        body=body,
    )


def docker_maintain_event(
    result: DockerMaintainResult, summary: str, *, host: str | None = None
) -> NotifyEvent:
    """The event for one `jt docker maintain` run: ``error`` on any failure, else ``info``."""
    where = host or _host()
    if result.failures:
        return NotifyEvent(
            level="error",
            kind="jt.docker.maintain",
            title=f"docker maintain failed on {where}: {len(result.failures)} failure(s)",
            body="\n".join([*result.failures, "", summary]),
            dedupe_key=f"jt:docker-maintain:{where}:failed",
        )
    return NotifyEvent(
        level="info",
        kind="jt.docker.maintain",
        title=f"docker maintain ok on {where}",
        body=summary,
    )


class Notifier:
    """Send :class:`NotifyEvent` through the sb-notify CLI."""

    def __init__(self, runner: ShellRunner, config: NotifyConfig) -> None:
        self.runner = runner
        self.config = config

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
        if event.body:
            command += ["--body", event.body]
        if event.dedupe_key:
            command += ["--dedupe-key", event.dedupe_key]
        if self.config.config_file is not None:
            command += ["--config", str(self.config.config_file)]

        result = self.runner.run(
            command,
            mutating=True,
            timeout=self.config.timeout_seconds,
            env=env or None,
        )
        outcome = _EXIT_CODES.get(result.returncode, NotifyOutcome.FAILED)
        if result.returncode == 127:
            outcome = NotifyOutcome.UNAVAILABLE
        lines = (result.stderr.strip() or result.stdout.strip()).splitlines()
        detail = lines[-1] if lines else ""
        logger.info("notify.send", kind=event.kind, level=event.level, outcome=outcome.value)
        return NotifyResult(event=event, outcome=outcome, detail=detail)

    def _secrets(self) -> dict[str, str]:
        """Resolve ``secret_refs`` with ``op read``. Raises RuntimeError naming the var."""
        if not self.config.secret_refs:
            return {}
        op_env: dict[str, str] = {}
        token_file = self.config.op_token_file
        if not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") and token_file is not None:
            try:
                token = token_file.read_text().strip()
            except OSError as exc:
                raise RuntimeError(f"cannot read op token file {token_file}: {exc}") from exc
            if token:
                op_env["OP_SERVICE_ACCOUNT_TOKEN"] = token
        resolved: dict[str, str] = {}
        for name, ref in self.config.secret_refs.items():
            result = self.runner.run(["op", "read", ref], timeout=30, env=op_env or None)
            value = result.stdout.strip()
            if not result.ok or not value:
                # stderr from `op` names the reference, never the value.
                reason = result.stderr.strip().splitlines()[-1:] or ["empty value"]
                raise RuntimeError(f"op read failed for {name}: {reason[0]}")
            resolved[name] = value
        return resolved
