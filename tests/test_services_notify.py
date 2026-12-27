"""sb-notify integration: what jt reports and how it calls sb-notify (SB-1840)."""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from janitor.config import NotifyConfig
from janitor.models.common import HealthStatus
from janitor.models.k3s import K3sMaintainResult
from janitor.models.notify import DoctorRow, NotifyEvent, NotifyOutcome
from janitor.services.notify import Notifier, doctor_events, maintain_event
from janitor.services.schedule import build_plist
from tests.conftest import FakeRunner

SB = "/bin/sb-notify"
SECRET = "https://hooks.slack.com/services/T000/B000/not-a-real-secret"


@pytest.fixture
def on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.notify.which", lambda name: f"/bin/{name}")
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)


def _event() -> NotifyEvent:
    return NotifyEvent(level="warn", kind="jt.x", title="t", body="b", dedupe_key="k")


# ---------------------------------------------------------------- doctor_events


def test_doctor_events_only_rows_that_need_attention() -> None:
    rows = [
        DoctorRow(name="Python", status=HealthStatus.OK, detail="3.14"),
        DoctorRow(name="Git hygiene", status=HealthStatus.UNKNOWN, detail="never ran"),
        DoctorRow(name="Disk (/)", status=HealthStatus.ERROR, label="93.2% used", detail="31 GB"),
        DoctorRow(name="k3s upkeep", status=HealthStatus.WARN, detail="1 failure(s)"),
    ]
    events = doctor_events(rows, host="mini")
    assert [e.level for e in events] == ["error", "warn"]
    disk, upkeep = events
    assert disk.title == "Disk (/) 93.2% used on mini"
    assert disk.kind == "jt.doctor.disk"
    assert disk.body == "31 GB"
    assert upkeep.title == "k3s upkeep warn on mini"


def test_doctor_dedupe_key_changes_when_a_warning_escalates() -> None:
    """A standing warning repeats its key (sb-notify drops it); an error is news."""
    warn = doctor_events([DoctorRow(name="Disk (/)", status=HealthStatus.WARN)], host="m")
    again = doctor_events([DoctorRow(name="Disk (/)", status=HealthStatus.WARN)], host="m")
    error = doctor_events([DoctorRow(name="Disk (/)", status=HealthStatus.ERROR)], host="m")
    assert warn[0].dedupe_key == again[0].dedupe_key == "jt:doctor:m:disk:warn"
    assert error[0].dedupe_key != warn[0].dedupe_key


def test_doctor_events_all_ok_is_silent() -> None:
    assert doctor_events([DoctorRow(name="Python", status=HealthStatus.OK)], host="m") == []


# ---------------------------------------------------------------- maintain_event


def test_maintain_event_success_is_info_without_dedupe() -> None:
    result = K3sMaintainResult(ran_at="2026-12-04T00:00:00+00:00", trim="/mnt/data: 3 GiB")
    event = maintain_event(result, "1 image(s)", host="mini")
    assert event.level == "info"
    assert event.title == "k3s maintain ok on mini"
    assert event.body == "1 image(s)\n/mnt/data: 3 GiB"
    assert event.dedupe_key is None


def test_maintain_event_failure_is_error_with_every_failure() -> None:
    result = K3sMaintainResult(ran_at="x", failures=["images: boom", "trim: busy"])
    event = maintain_event(result, "summary", host="mini")
    assert event.level == "error"
    assert "2 failure(s)" in event.title
    assert "images: boom" in event.body and "trim: busy" in event.body
    assert event.dedupe_key == "jt:k3s-maintain:mini:failed"


# ---------------------------------------------------------------- Notifier.send


def test_send_builds_the_sb_notify_command(on_path: None, tmp_path: Path) -> None:
    fake = FakeRunner()
    config = NotifyConfig(config_file=tmp_path / "c.toml", linear_file=False)
    result = Notifier(fake, config).send(_event())
    assert result.outcome is NotifyOutcome.SENT and result.ok
    assert fake.calls == [
        [
            SB,
            "send",
            "--source",
            "jt",
            "--level",
            "warn",
            "--kind",
            "jt.x",
            "--title",
            "t",
            "--body",
            "b",
            "--dedupe-key",
            "k",
            "--config",
            str(tmp_path / "c.toml"),
        ]
    ]


def test_send_omits_empty_body_and_dedupe(on_path: None) -> None:
    fake = FakeRunner()
    Notifier(fake, NotifyConfig()).send(NotifyEvent(level="info", kind="k", title="t"))
    assert "--body" not in fake.calls[0] and "--dedupe-key" not in fake.calls[0]
    assert "--config" not in fake.calls[0]


@pytest.mark.parametrize(
    ("code", "outcome", "ok"),
    [
        (1, NotifyOutcome.FAILED, False),
        (2, NotifyOutcome.FAILED, False),
        (3, NotifyOutcome.SUPPRESSED, True),
        (4, NotifyOutcome.UNROUTED, False),
        (9, NotifyOutcome.FAILED, False),
        (127, NotifyOutcome.UNAVAILABLE, False),
    ],
)
def test_send_reads_sb_notify_exit_codes(
    on_path: None, code: int, outcome: NotifyOutcome, ok: bool
) -> None:
    fake = FakeRunner()
    fake.stub([SB, "send"], returncode=code, stderr="line one\nslack: HTTP 404")
    result = Notifier(fake, NotifyConfig()).send(_event())
    assert result.outcome is outcome and result.ok is ok
    assert result.detail == "slack: HTTP 404"


def test_send_disabled_runs_nothing(on_path: None) -> None:
    fake = FakeRunner()
    result = Notifier(fake, NotifyConfig(enabled=False)).send(_event())
    assert result.outcome is NotifyOutcome.SKIPPED and result.ok
    assert fake.calls == []


def test_send_dry_run_reads_no_secret(on_path: None) -> None:
    fake = FakeRunner(dry_run=True)
    config = NotifyConfig(secret_refs={"HOOK": "op://agents/sb-slack/alerts-webhook"})
    result = Notifier(fake, config).send(_event())
    assert result.outcome is NotifyOutcome.SKIPPED
    assert fake.calls == []


def test_send_without_sb_notify_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.notify.which", lambda _: None)
    fake = FakeRunner()
    result = Notifier(fake, NotifyConfig()).send(_event())
    assert result.outcome is NotifyOutcome.UNAVAILABLE
    assert "not on PATH" in result.detail
    assert fake.calls == []


# ---------------------------------------------------------------- secrets


def test_secret_goes_to_the_environment_never_argv(on_path: None, tmp_path: Path) -> None:
    token = tmp_path / "agent-token"
    token.write_text("ops_token\n")
    fake = FakeRunner()
    fake.stub(["op", "read"], stdout=SECRET + "\n")
    config = NotifyConfig(
        secret_refs={"SB_NOTIFY_SLACK_ALERTS_WEBHOOK": "op://agents/sb-slack/alerts-webhook"},
        op_token_file=token,
        linear_file=False,
    )
    result = Notifier(fake, config).send(_event())
    assert result.outcome is NotifyOutcome.SENT
    op_call, send_call = fake.calls
    assert op_call == ["op", "read", "op://agents/sb-slack/alerts-webhook"]
    assert SECRET not in " ".join(send_call)
    op_env, send_env = fake.envs
    assert op_env == {"OP_SERVICE_ACCOUNT_TOKEN": "ops_token"}
    assert send_env == {"SB_NOTIFY_SLACK_ALERTS_WEBHOOK": SECRET}


def test_token_file_ignored_when_token_already_in_env(
    on_path: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "from-shell")
    fake = FakeRunner()
    fake.stub(["op", "read"], stdout=SECRET)
    config = NotifyConfig(secret_refs={"H": "op://a/b/c"}, op_token_file=tmp_path / "missing")
    assert Notifier(fake, config).send(_event()).outcome is NotifyOutcome.SENT
    # op read ran with the inherited environment: no extra env, and no file read.
    assert fake.envs == [{"H": SECRET}]


def test_op_read_failure_names_the_var_not_the_value(on_path: None) -> None:
    fake = FakeRunner()
    fake.stub(["op", "read"], returncode=1, stderr='[ERROR] "agents" isn\'t a vault')
    config = NotifyConfig(secret_refs={"HOOK": "op://agents/sb-slack/x"})
    result = Notifier(fake, config).send(_event())
    assert result.outcome is NotifyOutcome.FAILED
    assert result.detail.startswith("op read failed for HOOK")
    assert not any(c[0] == SB for c in fake.calls)


def test_op_read_empty_value_fails(on_path: None) -> None:
    fake = FakeRunner()
    fake.stub(["op", "read"], stdout="  \n")
    result = Notifier(fake, NotifyConfig(secret_refs={"HOOK": "op://a/b/c"})).send(_event())
    assert result.outcome is NotifyOutcome.FAILED
    assert "empty value" in result.detail


def test_unreadable_token_file_fails_cleanly(on_path: None, tmp_path: Path) -> None:
    fake = FakeRunner()
    config = NotifyConfig(secret_refs={"HOOK": "op://a/b/c"}, op_token_file=tmp_path / "nope")
    result = Notifier(fake, config).send(_event())
    assert result.outcome is NotifyOutcome.FAILED
    assert "cannot read op token file" in result.detail
    assert fake.calls == []


# ---------------------------------------------------------------- build_plist


def test_build_plist_every_seconds() -> None:
    data = plistlib.loads(
        build_plist(label="x", program=["jt"], every_seconds=14400, log_file=Path("/l"))
    )
    assert data["StartInterval"] == 14400
    assert "StartCalendarInterval" not in data


@pytest.mark.parametrize("kwargs", [{}, {"hour": 4, "every_seconds": 60}])
def test_build_plist_needs_exactly_one_schedule(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        build_plist(label="x", program=["jt"], log_file=Path("/l"), **kwargs)  # type: ignore[arg-type]
