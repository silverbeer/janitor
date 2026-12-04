"""`--notify` on `jt doctor` and `jt k3s maintain`, and `jt doctor schedule` (SB-1840)."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janitor.main import app
from janitor.models.common import HealthStatus
from janitor.models.notify import DoctorRow
from janitor.services.k3s import load_maintain_result
from tests.conftest import FakeRunner

runner = CliRunner()
pytestmark = pytest.mark.integration

SB = "/bin/sb-notify"
VM = ["rdctl", "shell", "--", "sudo"]
ENV = {"COLUMNS": "200"}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    f = FakeRunner()
    monkeypatch.setattr("janitor.main.ShellRunner", lambda **_: f)
    monkeypatch.setattr("janitor.services.notify.which", lambda name: f"/bin/{name}")
    return f


def _sends(fake: FakeRunner) -> list[list[str]]:
    return [c for c in fake.calls if c[:2] == [SB, "send"]]


def _arg(call: list[str], flag: str) -> str:
    return call[call.index(flag) + 1]


# ---------------------------------------------------------------- doctor


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[DoctorRow]:
    found = [
        DoctorRow(name="Python", status=HealthStatus.OK, detail="3.14.0"),
        DoctorRow(name="Disk (/)", status=HealthStatus.ERROR, label="93.2% used", detail="31 GB"),
        DoctorRow(name="Git hygiene", status=HealthStatus.UNKNOWN, detail="no recorded prune"),
    ]
    monkeypatch.setattr("janitor.commands.doctor._collect", lambda state: found)
    return found


def test_doctor_without_notify_sends_nothing(fake: FakeRunner, rows: list[DoctorRow]) -> None:
    result = runner.invoke(app, ["doctor"], env=ENV)
    assert result.exit_code == 0, result.stdout
    assert "93.2% used" in result.stdout and "Critical issues detected" in result.stdout
    assert _sends(fake) == []


def test_doctor_notify_sends_each_problem_row(fake: FakeRunner, rows: list[DoctorRow]) -> None:
    result = runner.invoke(app, ["doctor", "--notify"], env=ENV)
    assert result.exit_code == 0, result.stdout
    (send,) = _sends(fake)
    assert _arg(send, "--level") == "error"
    assert _arg(send, "--title").startswith("Disk (/) 93.2% used on ")
    assert "Notify sent" in result.stdout


def test_doctor_notify_all_ok_is_quiet(fake: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "janitor.commands.doctor._collect",
        lambda state: [DoctorRow(name="Python", status=HealthStatus.OK)],
    )
    result = runner.invoke(app, ["doctor", "--notify"], env=ENV)
    assert "All systems healthy" in result.stdout
    assert "nothing to report" in result.stdout
    assert _sends(fake) == []


def test_doctor_notify_failure_is_reported_not_fatal(
    fake: FakeRunner, rows: list[DoctorRow]
) -> None:
    fake.stub([SB, "send"], returncode=1, stderr="slack-alerts: HTTP 404")
    result = runner.invoke(app, ["doctor", "--notify"], env=ENV)
    assert result.exit_code == 0
    assert "Notify failed" in result.output and "HTTP 404" in result.output


# ---------------------------------------------------------------- maintain


@pytest.fixture
def k3s(fake: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    monkeypatch.setattr("janitor.services.k3s.which", lambda name: f"/bin/{name}")
    fake.stub([*VM, "k3s", "crictl", "images"], stdout=json.dumps({"images": []}))
    fake.stub([*VM, "k3s", "crictl", "ps"], stdout=json.dumps({"containers": []}))
    fake.stub(["kubectl", "--context", "rancher-desktop", "get"], stdout=json.dumps({"items": []}))
    fake.stub([*VM, "buildctl", "--addr"], stdout=json.dumps([]))
    fake.stub([*VM, "fstrim"], stdout="/mnt/data: 3 GiB trimmed")
    return fake


def test_maintain_notify_success_is_info(k3s: FakeRunner) -> None:
    env = {**ENV, "JANITOR_NOTIFY__HOST": "mac-mini"}
    result = runner.invoke(app, ["--yes", "k3s", "maintain", "--notify"], env=env)
    assert result.exit_code == 0, result.output
    (send,) = _sends(k3s)
    assert _arg(send, "--title") == "k3s maintain ok on mac-mini"
    assert _arg(send, "--level") == "info"
    assert _arg(send, "--kind") == "jt.k3s.maintain"
    assert "3 GiB trimmed" in _arg(send, "--body")


def test_maintain_notify_failure_is_error_and_still_exits_1(k3s: FakeRunner) -> None:
    k3s.stub([*VM, "fstrim", "-v"], returncode=1, stderr="busy")
    result = runner.invoke(app, ["--yes", "k3s", "maintain", "--notify"], env=ENV)
    assert result.exit_code == 1
    (send,) = _sends(k3s)
    assert _arg(send, "--level") == "error"
    assert "--dedupe-key" in send


def test_maintain_crash_is_recorded_and_reported(
    k3s: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: object) -> None:
        raise OSError("rdctl vanished")

    monkeypatch.setattr("janitor.services.k3s.K3sService.maintain", boom)
    result = runner.invoke(app, ["--yes", "k3s", "maintain", "--notify"], env=ENV)
    assert result.exit_code == 1
    assert "maintain crashed: OSError: rdctl vanished" in result.output
    import os

    last = load_maintain_result(Path(os.environ["JANITOR_K3S__STATE_FILE"]))
    assert last is not None and last.failures
    (send,) = _sends(k3s)
    assert _arg(send, "--level") == "error"


def test_maintain_without_notify_sends_nothing(k3s: FakeRunner) -> None:
    result = runner.invoke(app, ["--yes", "k3s", "maintain"], env=ENV)
    assert result.exit_code == 0
    assert _sends(k3s) == []


# ---------------------------------------------------------------- schedules


@pytest.fixture
def darwin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for module in ("doctor", "k3s"):
        monkeypatch.setattr(f"janitor.commands.{module}.which", lambda _: "/bin/jt")
        monkeypatch.setattr(f"janitor.commands.{module}.sys.platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path / "Library" / "LaunchAgents"


def test_doctor_schedule_install_status_uninstall(fake: FakeRunner, darwin: Path) -> None:
    env = {**ENV, "JANITOR_DOCTOR__LOG_FILE": str(darwin.parent / "d.log")}
    result = runner.invoke(app, ["doctor", "schedule", "install"], env=env)
    assert result.exit_code == 0, result.output
    assert "every 4h" in result.stdout
    data = plistlib.loads((darwin / "com.silverbeer.janitor.doctor.plist").read_bytes())
    assert data["ProgramArguments"] == ["/bin/jt", "doctor", "--notify"]
    assert data["StartInterval"] == 4 * 3600
    # Installing must not have run the health check itself.
    assert "Janitor Doctor" not in result.stdout

    result = runner.invoke(app, ["doctor", "schedule", "status"], env=env)
    assert "loaded" in result.stdout and "every 4h" in result.stdout

    result = runner.invoke(app, ["doctor", "schedule", "uninstall"], env=env)
    assert "Removed" in result.stdout


def test_doctor_schedule_refused_by_launchctl(fake: FakeRunner, darwin: Path) -> None:
    fake.stub(["launchctl", "bootstrap"], returncode=5, stderr="denied")
    result = runner.invoke(app, ["doctor", "schedule", "install"], env=ENV)
    assert result.exit_code == 1


def test_doctor_schedule_needs_jt_and_macos(
    fake: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("janitor.commands.doctor.sys.platform", "linux")
    assert runner.invoke(app, ["doctor", "schedule", "install"]).exit_code == 1
    monkeypatch.setattr("janitor.commands.doctor.sys.platform", "darwin")
    monkeypatch.setattr("janitor.commands.doctor.which", lambda _: None)
    result = runner.invoke(app, ["doctor", "schedule", "install"])
    assert result.exit_code == 1 and "not on PATH" in result.stdout


def test_doctor_schedule_uninstall_when_absent(fake: FakeRunner, darwin: Path) -> None:
    result = runner.invoke(app, ["doctor", "schedule", "uninstall"])
    assert "Nothing was installed" in result.stdout


def test_k3s_schedule_passes_notify(fake: FakeRunner, darwin: Path) -> None:
    env = {**ENV, "JANITOR_K3S__LOG_FILE": str(darwin.parent / "k.log")}
    result = runner.invoke(app, ["k3s", "schedule", "install"], env=env)
    assert result.exit_code == 0, result.output
    data = plistlib.loads((darwin / "com.silverbeer.janitor.k3s-maintain.plist").read_bytes())
    assert data["ProgramArguments"][-1] == "--notify"
