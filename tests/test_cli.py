"""End-to-end CLI integration tests using Typer's CliRunner."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from janitor.main import app
from tests.conftest import FakeRunner

runner = CliRunner()


@pytest.fixture
def patched_runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    """Force every command to use a single FakeRunner instance."""
    fake = FakeRunner()
    monkeypatch.setattr("janitor.main.ShellRunner", lambda **_: fake)
    return fake


pytestmark = pytest.mark.integration


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "Janitor" in result.stdout


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "Janitor" in result.stdout


def test_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "housekeeping" in result.stdout.lower()


def test_doctor(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.system.which", lambda _: None)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "Doctor" in result.stdout


def _doctor_with_disk(monkeypatch: pytest.MonkeyPatch, percent: int) -> str:
    """Run `jt doctor` with every tool healthy and the disk at `percent`."""
    from pathlib import Path

    from janitor.models.common import HealthStatus, ToolCheck
    from janitor.models.disk import DiskUsage

    monkeypatch.setattr(
        "janitor.services.system.SystemService.all_checks",
        lambda self: [
            ToolCheck(name="Python", available=True, status=HealthStatus.OK, version="3.14.0")
        ],
    )
    monkeypatch.setattr(
        "janitor.services.disk.DiskService.usage",
        lambda self, path=None: DiskUsage(
            path=Path("/"), total=100, used=percent, free=100 - percent
        ),
    )
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    return result.stdout


def test_doctor_verdict_escalates_on_a_full_disk(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug this covers: 97.9% used, summary said "All systems healthy".

    The row's threshold was a local variable the verdict never saw, so a
    scheduled check would have reported fine every day until the disk filled
    and ingest stopped (SB-861).
    """
    out = _doctor_with_disk(monkeypatch, 98)
    assert "Critical" in out
    assert "All systems healthy" not in out


def test_doctor_verdict_warns_on_a_filling_disk(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_disk(monkeypatch, 80)
    assert "attention" in out.lower()
    assert "All systems healthy" not in out


def test_doctor_still_reports_healthy_with_room_to_spare(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "All systems healthy" in _doctor_with_disk(monkeypatch, 50)


def test_doctor_tool_failure_still_dominates_a_healthy_disk(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No regression: the disk must not be able to downgrade a tool ERROR."""
    from pathlib import Path

    from janitor.models.common import HealthStatus, ToolCheck
    from janitor.models.disk import DiskUsage

    monkeypatch.setattr(
        "janitor.services.system.SystemService.all_checks",
        lambda self: [
            ToolCheck(name="Docker", available=False, status=HealthStatus.ERROR, detail="missing")
        ],
    )
    monkeypatch.setattr(
        "janitor.services.disk.DiskService.usage",
        lambda self, path=None: DiskUsage(path=Path("/"), total=100, used=10, free=90),
    )
    result = runner.invoke(app, ["doctor"])
    assert "Critical" in result.stdout


def test_docker_status(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.docker.which", lambda _: "/usr/bin/docker")
    patched_runner.stub(["docker", "info"], stdout="ok")
    patched_runner.stub(
        ["docker", "system", "df"],
        stdout=json.dumps(
            {
                "Type": "Images",
                "TotalCount": 1,
                "Active": 1,
                "Size": "1GB",
                "Reclaimable": "0B (0%)",
            }
        ),
    )
    result = runner.invoke(app, ["docker", "status"])
    assert result.exit_code == 0
    assert "Docker Disk Usage" in result.stdout


def test_docker_unavailable(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.docker.which", lambda _: None)
    result = runner.invoke(app, ["docker", "status"])
    assert result.exit_code == 1


def test_disk_usage() -> None:
    result = runner.invoke(app, ["disk", "usage", "/"])
    assert result.exit_code == 0
    assert "Disk Usage" in result.stdout


def test_brew_unavailable(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.brew.which", lambda _: None)
    result = runner.invoke(app, ["brew", "status"])
    assert result.exit_code == 1


def test_dry_run_prune(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.docker.which", lambda _: "/usr/bin/docker")
    patched_runner.stub(["docker", "info"], stdout="ok")
    patched_runner.stub(["docker", "system", "df"], stdout="{}")
    result = runner.invoke(app, ["--dry-run", "docker", "prune"])
    assert result.exit_code == 0
    assert "Dry-run" in result.stdout


def test_k3s_unavailable(patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: None)
    result = runner.invoke(app, ["k3s", "status"])
    assert result.exit_code == 1


def test_logs_size_empty(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("JANITOR_LOGS__PATHS", f'["{tmp_path}"]')
    result = runner.invoke(app, ["logs", "size"])
    assert result.exit_code == 0


# --- Docker build cache row (SB-2305) ------------------------------------------


def _doctor_with_docker_cache(
    fake: FakeRunner, monkeypatch: pytest.MonkeyPatch, size: str, *, docker_ok: bool = True
) -> str:
    from pathlib import Path

    from janitor.models.common import HealthStatus, ToolCheck
    from janitor.models.disk import DiskUsage

    status = HealthStatus.OK if docker_ok else HealthStatus.UNKNOWN
    monkeypatch.setattr(
        "janitor.services.system.SystemService.all_checks",
        lambda self: [ToolCheck(name="Docker", available=docker_ok, status=status, version="29")],
    )
    monkeypatch.setattr(
        "janitor.services.disk.DiskService.usage",
        lambda self, path=None: DiskUsage(path=Path("/"), total=100, used=10, free=90),
    )
    fake.stub(
        ["docker", "system", "df"],
        stdout=json.dumps({"Type": "Build Cache", "Size": size, "Reclaimable": "0B"}),
    )
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    return result.stdout


def test_doctor_warns_on_big_docker_build_cache(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_docker_cache(patched_runner, monkeypatch, "27.87GB")
    assert "Docker build cache" in out
    assert "need attention" in out


def test_doctor_small_docker_build_cache_is_ok(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_docker_cache(patched_runner, monkeypatch, "2GB")
    assert "Docker build cache" in out
    assert "All systems healthy" in out


def test_doctor_no_docker_build_cache_row_without_docker(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_docker_cache(patched_runner, monkeypatch, "99GB", docker_ok=False)
    assert "Docker build cache" not in out
    assert not any(c[:3] == ["docker", "system", "df"] for c in patched_runner.calls)


# --- k3s build cache row (SB-1631) ---------------------------------------------


def _doctor_with_build_cache(
    fake: FakeRunner, monkeypatch: pytest.MonkeyPatch, **stub: object
) -> str:
    monkeypatch.setattr("janitor.services.k3s.which", lambda name: f"/bin/{name}")
    fake.stub(["rdctl", "shell", "--", "sudo", "buildctl"], **stub)  # type: ignore[arg-type]
    return _doctor_with_disk(monkeypatch, 10)


def test_doctor_warns_on_big_build_cache(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_build_cache(
        patched_runner,
        monkeypatch,
        stdout=json.dumps([{"size": 54 * 1024**3, "inUse": False}]),
    )
    assert "k3s build cache" in out
    assert "need attention" in out


def test_doctor_small_build_cache_is_ok(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_build_cache(
        patched_runner, monkeypatch, stdout=json.dumps([{"size": 1024, "inUse": False}])
    )
    assert "k3s build cache" in out
    assert "All systems healthy" in out


def test_doctor_unreachable_buildkit_is_unknown_not_a_warning(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _doctor_with_build_cache(patched_runner, monkeypatch, returncode=1)
    assert "unreachable" in out
    assert "All systems healthy" in out


def test_doctor_no_build_cache_row_without_vm(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: None)
    out = _doctor_with_disk(monkeypatch, 10)
    assert "k3s build cache" not in out


# --- k3s version row (SB-1833) -------------------------------------------------


def _doctor_with_versions(
    fake: FakeRunner, monkeypatch: pytest.MonkeyPatch, local: str, prod: str | None
) -> str:
    monkeypatch.setenv("JANITOR_K3S__REFERENCE_CONTEXT", "lke-ctx")
    monkeypatch.setattr("janitor.services.k3s.which", lambda name: f"/bin/{name}")
    fake.stub(["kubectl", "--context", "rancher-desktop", "version"], stdout=local)
    if prod is None:
        fake.stub(["kubectl", "--context", "lke-ctx", "version"], returncode=1)
    else:
        fake.stub(["kubectl", "--context", "lke-ctx", "version"], stdout=prod)
    result = runner.invoke(app, ["doctor"], env={"COLUMNS": "250"})
    assert result.exit_code == 0
    return result.stdout


def _server(git: str) -> str:
    major, minor = git.lstrip("v").split(".")[:2]
    return json.dumps({"serverVersion": {"major": major, "minor": minor, "gitVersion": git}})


def _healthy_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    from janitor.models.common import HealthStatus, ToolCheck
    from janitor.models.disk import DiskUsage

    monkeypatch.setattr(
        "janitor.services.system.SystemService.all_checks",
        lambda self: [
            ToolCheck(name="Python", available=True, status=HealthStatus.OK, version="3.14.0")
        ],
    )
    monkeypatch.setattr(
        "janitor.services.disk.DiskService.usage",
        lambda self, path=None: DiskUsage(path=Path("/"), total=100, used=10, free=90),
    )


def test_doctor_warns_when_local_k3s_lags_prod(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_rest(monkeypatch)
    out = _doctor_with_versions(
        patched_runner, monkeypatch, _server("v1.32.6+k3s1"), _server("v1.36.6")
    )
    assert "k3s version" in out
    assert "4 minors behind" in out
    assert "rdctl set --kubernetes.version=1.36.6" in out
    assert "need attention" in out


def test_doctor_k3s_version_in_step_is_ok(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_rest(monkeypatch)
    out = _doctor_with_versions(
        patched_runner, monkeypatch, _server("v1.36.6+k3s1"), _server("v1.36.6")
    )
    assert "k3s version" in out and "local v1.36.6, prod v1.36.6" in out
    assert "All systems healthy" in out


def test_doctor_unreachable_prod_is_unknown_not_a_warning(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_rest(monkeypatch)
    out = _doctor_with_versions(patched_runner, monkeypatch, _server("v1.32.6+k3s1"), None)
    assert "`lke-ctx` unreachable" in out
    assert "All systems healthy" in out


def test_doctor_k3s_version_unknown_without_reference(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANITOR_K3S__REFERENCE_CONTEXT", "")
    monkeypatch.setattr("janitor.services.k3s.which", lambda name: f"/bin/{name}")
    out = _doctor_with_disk(monkeypatch, 10)
    assert "k3s version" in out and "reference_context" in out
    assert "All systems healthy" in out


def test_doctor_no_k3s_version_row_without_kubectl(
    patched_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: None)
    assert "k3s version" not in _doctor_with_disk(monkeypatch, 10)


# --- doctor: Rust build output (SB-2064) -------------------------------------


def _doctor_with_cargo(
    monkeypatch: pytest.MonkeyPatch, tmp_path, sizes: dict[str, int], warn_gb: str
) -> str:  # type: ignore[no-untyped-def]
    from pathlib import Path

    from janitor.models.disk import FileEntry

    monkeypatch.setattr("janitor.services.system.which", lambda _: None)
    monkeypatch.setenv("JANITOR_DISK__CARGO_WARN_GB", warn_gb)
    entries = [
        FileEntry(path=Path(f"/r/{name}/target"), size=size, is_dir=True)
        for name, size in sorted(sizes.items(), key=lambda kv: -kv[1])
    ]
    monkeypatch.setattr(
        "janitor.services.disk.DiskService.cargo_targets",
        lambda self, roots, min_size=0: entries,
    )
    result = runner.invoke(app, ["doctor"], env={"COLUMNS": "250"})
    assert result.exit_code == 0, result.output
    return result.stdout


def test_doctor_warns_on_huge_rust_target(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    out = _doctor_with_cargo(
        monkeypatch, tmp_path, {"mt-dt": 46 * 1024**3, "x": 20 * 1024**3, "y": 10}, "10"
    )
    assert "Rust build output" in out
    assert "mt-dt/target" in out and "+1 more" in out and "jt disk cargo-clean" in out


def test_doctor_small_rust_targets_are_ok(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    out = _doctor_with_cargo(monkeypatch, tmp_path, {"a": 1024, "b": 2048}, "10")
    assert "2 target/ dir(s)" in out


def test_doctor_no_rust_row_without_targets(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    out = _doctor_with_cargo(monkeypatch, tmp_path, {}, "10")
    assert "Rust build output" not in out


def test_doctor_rust_row_disabled_by_zero(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    out = _doctor_with_cargo(monkeypatch, tmp_path, {"mt-dt": 46 * 1024**3}, "0")
    assert "Rust build output" not in out
