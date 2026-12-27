"""How jt alerts look and the Linear ticket link they carry (SB-2331)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from janitor.config import NotifyConfig
from janitor.models.common import HealthStatus
from janitor.models.docker import DockerMaintainResult
from janitor.models.k3s import K3sMaintainResult
from janitor.models.notify import DoctorRow, NotifyEvent, NotifyOutcome
from janitor.services.notify import (
    Notifier,
    docker_maintain_event,
    doctor_events,
    maintain_event,
)
from janitor.services.notify_format import (
    doctor_message,
    hint_for,
    hint_label,
    icon_for,
    linear_ticket_url,
    maintain_message,
    split_hint,
    usage_bar,
)
from janitor.services.shell import CommandResult
from tests.conftest import FakeRunner

SB = "/bin/sb-notify"


@pytest.fixture
def on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.notify.which", lambda name: f"/bin/{name}")
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)


# ---------------------------------------------------------------- pieces


@pytest.mark.parametrize(
    ("label", "bar"),
    [
        ("83.0% used", "█████████████████░░░ 83%"),
        ("0% used", "░" * 20 + " 0%"),
        ("140% used", "█" * 20 + " 100%"),
        ("warn", None),
        (None, None),
    ],
)
def test_usage_bar(label: str | None, bar: str | None) -> None:
    assert usage_bar(label) == bar


def test_split_hint_and_defaults() -> None:
    assert split_hint("27.9 GB — `jt --yes docker maintain`") == (
        "27.9 GB",
        "jt --yes docker maintain",
    )
    assert split_hint("78 GB free") == ("78 GB free", None)
    assert hint_for("disk", "78 GB free") == "jt disk reclaim"
    assert hint_for("disk", "x — `jt own`") == "jt own"
    assert hint_for("k3s-version", "v1.36") is None


@pytest.mark.parametrize(
    ("command", "label"),
    [
        ("jt disk reclaim", "🔍 See what can be freed"),
        ("jt git audit", "🔍 See what needs review"),
        ("jt k3s schedule status", "🔍 Check the schedule"),
        ("tail -50 /x.log", "📜 Read the log"),
        ("jt --dry-run disk cargo-clean", "🔍 Preview the cleanup"),
        ("jt --yes docker maintain", "🧹 Free it"),
        ("jt something", "🔍 Look into it"),
    ],
)
def test_hint_label_says_what_the_command_does(command: str, label: str) -> None:
    assert hint_label(command) == label


def test_icons() -> None:
    assert icon_for("disk") == "💾"
    assert icon_for("docker-build-cache") == "🐳"
    assert icon_for("something-else") == "🩺"


# ---------------------------------------------------------------- messages


def test_doctor_message_disk_layout() -> None:
    message = doctor_message(
        name="Disk (/)",
        slug="disk",
        level="warn",
        status_text="83.0% used",
        detail="78.3 GB free of 460.4 GB",
        label="83.0% used",
        host="mac-mini",
    )
    lines = message.splitlines()
    # A bold-only first line is what sb-notify turns into Slack's header block.
    assert lines[0] == "<b>💾 Disk (/) · 83.0% used</b>"
    assert lines[1] == "⚠️ Warning on <b>mac-mini</b>"
    assert "<code>█████████████████░░░ 83%</code>" in lines
    assert "<hr>" in lines
    assert lines[-1] == "🔍 See what can be freed: <code>jt disk reclaim</code>"


def test_doctor_message_escapes_html() -> None:
    message = doctor_message(
        name="A<b>",
        slug="x",
        level="error",
        status_text="critical",
        detail="1 < 2 & 3",
        label=None,
        host="h",
    )
    assert "A&lt;b&gt;" in message and "1 &lt; 2 &amp; 3" in message
    assert "🚨 Error" in message and "<hr>" not in message


def test_maintain_message_ok_and_failed() -> None:
    ok = maintain_message(
        what="Docker cleanup",
        icon="🐳",
        host="m",
        freed="13.7 GB",
        summary="1 of 1 removed",
        failures=[],
        extra="trimmed",
    )
    assert ok.splitlines()[0] == "<b>🐳 Docker cleanup · 13.7 GB freed</b>"
    assert "<i>trimmed</i>" in ok and "<hr>" not in ok
    nothing = maintain_message(
        what="k3s upkeep", icon="☸️", host="m", freed=None, summary="s", failures=[]
    )
    assert nothing.startswith("<b>☸️ k3s upkeep · done</b>")
    failed = maintain_message(
        what="Docker cleanup",
        icon="🐳",
        host="m",
        freed=None,
        summary="s",
        failures=["a <x>", "b"],
        log_file="/l.log",
    )
    assert failed.startswith("<b>🚨 Docker cleanup failed · 2 failure(s)</b>")
    assert "<pre>a &lt;x&gt;\nb</pre>" in failed
    assert failed.endswith("📜 Read the log: <code>tail -50 /l.log</code>")


def test_linear_ticket_url() -> None:
    url = linear_ticket_url(
        team="SB",
        title="Disk (/) 83.0% used on mac-mini",
        body="78.3 GB free",
        kind="jt.doctor.disk",
        host="mac-mini",
        hint="jt disk reclaim",
        labels=["adhoc", "JT"],
        estimate=1,
        now=datetime(2026, 12, 27, 11, 8),
    )
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "linear.app", "/team/SB/new")
    query = parse_qs(parts.query)
    assert query["title"] == ["Disk (/) 83.0% used on mac-mini"]
    assert query["labels"] == ["adhoc,JT"]
    assert query["estimate"] == ["1"]
    description = query["description"][0]
    assert "78.3 GB free" in description
    assert "`jt disk reclaim`" in description
    assert "`jt.doctor.disk` on mac-mini, 2026-12-27 11:08" in description
    # Spaces travel as "+", as Linear's docs show.
    assert "+" in parts.query and " " not in url


def test_linear_ticket_url_without_labels_or_estimate() -> None:
    url = linear_ticket_url(
        team="X", title="t", body="", kind="k", host="h", hint=None, labels=[], estimate=None
    )
    query = parse_qs(urlsplit(url).query)
    assert set(query) == {"title", "description"}


# ---------------------------------------------------------------- events


def test_doctor_events_carry_message_and_hint() -> None:
    (event,) = doctor_events(
        [DoctorRow(name="Docker build cache", status=HealthStatus.WARN, detail="28 GB")],
        host="m",
    )
    assert event.message.startswith("<b>🐳 Docker build cache · needs attention</b>")
    assert event.hint == "jt --yes docker maintain"
    # The plain title is unchanged: dedupe and old sb-notify versions read it.
    assert event.title == "Docker build cache warn on m"


def test_maintain_events_carry_messages() -> None:
    k3s = maintain_event(
        K3sMaintainResult(ran_at="x", image_bytes=1024**3, trim="/mnt/data: 5 GB trimmed"),
        "1 image(s)",
        host="m",
    )
    assert k3s.message.startswith("<b>☸️ k3s upkeep · 1.0 GB freed</b>")
    assert k3s.hint is None
    failed = docker_maintain_event(
        DockerMaintainResult(ran_at="x", failures=["boom"]), "s", host="m", log_file="/d.log"
    )
    assert failed.level == "error" and failed.hint == "tail -50 /d.log"
    k3s_failed = maintain_event(
        K3sMaintainResult(ran_at="x", failures=["boom"]), "s", host="m", log_file="/k.log"
    )
    assert k3s_failed.hint == "tail -50 /k.log" and "<pre>boom</pre>" in k3s_failed.message


# ---------------------------------------------------------------- send


def _rich_event(level: str = "warn") -> NotifyEvent:
    return NotifyEvent(
        level=level, kind="jt.x", title="t", body="b", message="<b>m</b>", hint="jt fix"
    )


def _flag(call: list[str], name: str) -> list[str]:
    return [call[i + 1] for i, arg in enumerate(call) if arg == name]


def test_send_rich_message_with_ticket_button(on_path: None) -> None:
    fake = FakeRunner()
    Notifier(fake, NotifyConfig(host="mini", linear_file=False)).send(_rich_event())
    (call,) = fake.calls
    assert _flag(call, "--message") == ["<b>m</b>"]
    assert _flag(call, "--message-format") == ["html"]
    (button,) = _flag(call, "--button")
    label, _, url = button.partition("=")
    assert label == "📋 Create Linear ticket"
    assert url.startswith("https://linear.app/team/SB/new?")
    assert "jt+fix" in url and "mini" in url
    # Title and body still go, for sinks and versions that ignore the message.
    assert _flag(call, "--title") == ["t"] and _flag(call, "--body") == ["b"]


def test_clean_run_gets_no_ticket_button(on_path: None) -> None:
    fake = FakeRunner()
    Notifier(fake, NotifyConfig()).send(_rich_event("info"))
    assert "--message" in fake.calls[0] and "--button" not in fake.calls[0]


def test_empty_linear_team_turns_the_button_off(on_path: None) -> None:
    fake = FakeRunner()
    Notifier(fake, NotifyConfig(linear_team="")).send(_rich_event())
    assert "--message" in fake.calls[0] and "--button" not in fake.calls[0]


def test_rich_messages_off_sends_plain(on_path: None) -> None:
    fake = FakeRunner()
    Notifier(fake, NotifyConfig(rich_messages=False)).send(_rich_event())
    assert "--message" not in fake.calls[0] and "--button" not in fake.calls[0]


class _OldSbNotify(FakeRunner):
    """sb-notify < 0.9: a usage error (exit 2) on --message, fine without it."""

    def run(
        self,
        command: Sequence[str],
        *,
        check: bool = False,
        timeout: float | None = 60.0,
        mutating: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(list(command))
        code = 2 if "--message" in command else 0
        return CommandResult(command=list(command), returncode=code, stdout="", stderr="")


def test_old_sb_notify_gets_a_plain_resend(on_path: None) -> None:
    fake = _OldSbNotify()
    result = Notifier(fake, NotifyConfig(linear_file=False)).send(_rich_event())
    assert result.outcome is NotifyOutcome.SENT
    first, second = fake.calls
    assert "--message" in first
    assert "--message" not in second and "--button" not in second
    assert _flag(second, "--title") == ["t"]


def test_other_failures_are_not_resent(on_path: None) -> None:
    fake = FakeRunner()
    fake.stub([SB, "send"], returncode=1, stderr="slack: HTTP 500")
    result = Notifier(fake, NotifyConfig(linear_file=False)).send(_rich_event())
    assert result.outcome is NotifyOutcome.FAILED
    assert len(fake.calls) == 1
