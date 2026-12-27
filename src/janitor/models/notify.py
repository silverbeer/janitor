"""Models for alerts sent through sb-notify (SB-1840)."""

from __future__ import annotations

import enum

from pydantic import BaseModel

from janitor.models.common import HealthStatus

__all__ = ["DoctorRow", "NotifyEvent", "NotifyOutcome", "NotifyResult"]


class DoctorRow(BaseModel):
    """One row of `jt doctor`: rendered as a table row, reported when not OK."""

    name: str
    status: HealthStatus
    detail: str = ""
    #: Status cell text when it should say more than the icon (``93.2% used``).
    label: str | None = None


class NotifyEvent(BaseModel):
    """What jt tells sb-notify. sb-notify decides where, and whether, it goes."""

    level: str
    """sb-notify level: ``info``, ``warn``, ``error`` or ``critical``."""
    kind: str
    title: str
    body: str = ""
    dedupe_key: str | None = None
    message: str = ""
    """The whole message in Telegram's HTML subset (SB-2331); sb-notify sends it
    in place of title + body, converted per platform. Empty: title + body."""
    hint: str | None = None
    """The command that fixes it; goes into the Linear ticket link."""


class NotifyOutcome(enum.StrEnum):
    """What became of one send, read from sb-notify's exit code."""

    SENT = "sent"
    """Delivered to at least one sink, or held for quiet hours (exit 0)."""
    SUPPRESSED = "suppressed"
    """A repeat inside the dedupe window, or rate-limited (exit 3)."""
    UNROUTED = "unrouted"
    """No route in sb-notify's config matched (exit 4)."""
    FAILED = "failed"
    """Every sink failed, the config is bad, or a secret could not be read."""
    UNAVAILABLE = "unavailable"
    """sb-notify is not installed."""
    SKIPPED = "skipped"
    """Notifications are disabled, or this is a dry run."""


class NotifyResult(BaseModel):
    """Outcome of one send. Never raised: a broken alert path must not fail the job."""

    event: NotifyEvent
    outcome: NotifyOutcome
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when nothing needs fixing: sent, or deliberately not sent."""
        return self.outcome in (
            NotifyOutcome.SENT,
            NotifyOutcome.SUPPRESSED,
            NotifyOutcome.SKIPPED,
        )
