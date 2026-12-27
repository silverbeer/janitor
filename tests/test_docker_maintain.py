"""`jt docker maintain` and its weekly schedule (SB-1993)."""

from __future__ import annotations

import plistlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janitor.main import app
from janitor.models.docker import DockerImage, DockerMaintainResult, DockerUsage, DockerUsageRecord
from janitor.services.docker import DockerService
from janitor.services.notify import docker_maintain_event
from tests.conftest import FakeRunner

runner = CliRunner()
SB = "/bin/sb-notify"
ENV = {"COLUMNS": "200"}


def _usage(size: int) -> DockerUsage:
    return DockerUsage(records=[DockerUsageRecord(type="Images", size=size)])


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    """Docker available, two stale images, df shrinking from 10 GB to 7 GB."""
    fake = FakeRunner()
    monkeypatch.setattr("janitor.main.ShellRunner", lambda **_: fake)
    monkeypatch.setattr("janitor.services.docker.which", lambda _: "/bin/docker")
    monkeypatch.setattr("janitor.services.notify.which", lambda name: f"/bin/{name}")
    sizes: Iterator[int] = iter([10 * 1024**3, 7 * 1024**3])
    monkeypatch.setattr(DockerService, "usage", lambda self: _usage(next(sizes)))
    monkeypatch.setattr(
        DockerService,
        "stale_images",
        lambda self: [
            DockerImage(id="a", repository="w", tag="old1", stale=True),
            DockerImage(id="b", repository="w", tag="old2", stale=True),
        ],
    )
    return fake


def _service(fake: FakeRunner) -> DockerService:
    return DockerService(runner=fake)


# ---------------------------------------------------------------- service


def test_maintain_removes_stale_then_safe_prune(docker: FakeRunner) -> None:
    result = _service(docker).maintain()
    assert result.stale_found == 2 and result.stale_removed == 2
    assert ["docker", "rmi", "w:old1"] in docker.calls
    assert result.pruned == [
        "docker system prune --force",
        "docker builder prune --all --force --filter until=24h",
    ]
    assert result.freed == 3 * 1024**3
    assert result.failures == []


def test_maintain_never_touches_volumes_or_tagged_images(docker: FakeRunner) -> None:
    """An unused volume can be another project's local database."""
    _service(docker).maintain()
    flat = [arg for call in docker.calls for arg in call]
    assert "--volumes" not in flat
    # --all is only safe on the builder prune: on system prune it drops tagged images.
    system = [call for call in docker.calls if call[:3] == ["docker", "system", "prune"]]
    assert system and all("--all" not in call for call in system)


def test_maintain_prunes_build_cache_by_age(docker: FakeRunner) -> None:
    """SB-2279: referenced-but-stale cache goes, not only dangling cache."""
    result = _service(docker).maintain(build_cache_max_age_hours=48)
    assert result.pruned[-1] == "docker builder prune --all --force --filter until=48h"


def test_maintain_zero_age_keeps_dangling_only(docker: FakeRunner) -> None:
    result = _service(docker).maintain(build_cache_max_age_hours=0)
    assert result.pruned[-1] == "docker builder prune --force"


def test_maintain_without_build_cache(docker: FakeRunner) -> None:
    result = _service(docker).maintain(build_cache=False)
    assert result.pruned == ["docker system prune --force"]


def test_maintain_collects_prune_failures(docker: FakeRunner) -> None:
    docker.stub(["docker", "builder", "prune"], returncode=1, stderr="x\nbuildkit busy")
    result = _service(docker).maintain()
    assert result.failures == [
        "docker builder prune --all --force --filter until=24h: buildkit busy"
    ]
    assert "docker system prune --force" in result.pruned


def test_maintain_when_docker_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRunner()
    monkeypatch.setattr("janitor.services.docker.which", lambda _: "/bin/docker")
    fake.stub(["docker", "info"], returncode=1)
    result = DockerService(runner=fake).maintain()
    assert result.failures == ["docker unavailable (CLI missing or daemon down)"]
    assert not any(c[:2] == ["docker", "system"] for c in fake.calls)


def test_maintain_dry_run_measures_nothing_after(docker: FakeRunner) -> None:
    docker.dry_run = True
    result = _service(docker).maintain()
    assert result.dry_run and result.freed == 0


def test_docker_maintain_event() -> None:
    ok = docker_maintain_event(DockerMaintainResult(ran_at="x"), "s", host="mini")
    assert (ok.level, ok.title, ok.dedupe_key) == ("info", "docker maintain ok on mini", None)
    bad = docker_maintain_event(DockerMaintainResult(ran_at="x", failures=["f"]), "s", host="m")
    assert bad.level == "error" and bad.dedupe_key == "jt:docker-maintain:m:failed"
    assert bad.body.startswith("f")


# ---------------------------------------------------------------- CLI


def _sends(fake: FakeRunner) -> list[list[str]]:
    return [c for c in fake.calls if c[:2] == [SB, "send"]]


def test_cli_maintain_notify_success(docker: FakeRunner) -> None:
    result = runner.invoke(app, ["--yes", "docker", "maintain", "--notify"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "2 of 2 stale image(s) removed, 3.0 GB freed" in result.stdout
    (send,) = _sends(docker)
    assert send[send.index("--level") + 1] == "info"


def test_cli_maintain_failure_exits_1_and_reports(docker: FakeRunner) -> None:
    docker.stub(["docker", "system", "prune"], returncode=1, stderr="daemon gone")
    result = runner.invoke(app, ["--yes", "docker", "maintain", "--notify"], env=ENV)
    assert result.exit_code == 1
    (send,) = _sends(docker)
    assert send[send.index("--level") + 1] == "error"


def test_cli_maintain_declined(docker: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.commands.docker.confirm", lambda *_a, **_k: False)
    result = runner.invoke(app, ["docker", "maintain"])
    assert "Aborted" in result.stdout
    assert not any(c[:2] == ["docker", "rmi"] for c in docker.calls)


def test_cli_maintain_dry_run(docker: FakeRunner) -> None:
    docker.dry_run = True
    result = runner.invoke(app, ["--dry-run", "docker", "maintain"], env=ENV)
    assert result.exit_code == 0 and "Would free" in result.stdout


@pytest.fixture
def darwin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr("janitor.commands.docker.which", lambda _: "/bin/jt")
    monkeypatch.setattr("janitor.commands.docker.sys.platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path / "Library" / "LaunchAgents"


def test_schedule_install_status_uninstall(docker: FakeRunner, darwin: Path) -> None:
    env = {**ENV, "JANITOR_DOCKER__LOG_FILE": str(darwin.parent / "d.log")}
    result = runner.invoke(app, ["docker", "schedule", "install"], env=env)
    assert result.exit_code == 0, result.output
    assert "daily at 04:30" in result.stdout
    data = plistlib.loads((darwin / "com.silverbeer.janitor.docker-maintain.plist").read_bytes())
    assert data["ProgramArguments"] == ["/bin/jt", "--yes", "docker", "maintain", "--notify"]
    assert data["StartCalendarInterval"] == {"Hour": 4, "Minute": 30}
    assert "loaded" in runner.invoke(app, ["docker", "schedule", "status"], env=env).stdout
    assert "Removed" in runner.invoke(app, ["docker", "schedule", "uninstall"], env=env).stdout


def test_schedule_install_weekly_when_not_daily(docker: FakeRunner, darwin: Path) -> None:
    env = {
        **ENV,
        "JANITOR_DOCKER__LOG_FILE": str(darwin.parent / "d.log"),
        "JANITOR_DOCKER__SCHEDULE_DAILY": "false",
    }
    result = runner.invoke(app, ["docker", "schedule", "install"], env=env)
    assert result.exit_code == 0, result.output
    assert "weekly on Sunday at 04:30" in result.stdout
    data = plistlib.loads((darwin / "com.silverbeer.janitor.docker-maintain.plist").read_bytes())
    assert data["StartCalendarInterval"] == {"Hour": 4, "Minute": 30, "Weekday": 0}


def test_schedule_install_guards(docker: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.commands.docker.sys.platform", "linux")
    assert runner.invoke(app, ["docker", "schedule", "install"]).exit_code == 1
    monkeypatch.setattr("janitor.commands.docker.sys.platform", "darwin")
    monkeypatch.setattr("janitor.commands.docker.which", lambda _: None)
    assert runner.invoke(app, ["docker", "schedule", "install"]).exit_code == 1


def test_schedule_install_refused(docker: FakeRunner, darwin: Path) -> None:
    docker.stub(["launchctl", "bootstrap"], returncode=5)
    assert runner.invoke(app, ["docker", "schedule", "install"]).exit_code == 1
