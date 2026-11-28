"""Tests for the k3s/kubernetes service."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

import pytest

from janitor.config import K3sConfig
from janitor.models.common import CommandResult, HealthStatus
from janitor.models.k3s import K3sVersion
from janitor.services.k3s import K3sService
from tests.conftest import FakeRunner

_NODES = {
    "items": [
        {
            "metadata": {"name": "node-1", "labels": {"node-role.kubernetes.io/master": ""}},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {"kubeletVersion": "v1.30.0"},
            },
        }
    ]
}

_PODS = {
    "items": [
        {
            "metadata": {"namespace": "default", "name": "good"},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"ready": True, "restartCount": 0}],
            },
        },
        {
            "metadata": {"namespace": "default", "name": "bad"},
            "status": {
                "phase": "CrashLoopBackOff",
                "containerStatuses": [{"ready": False, "restartCount": 7}],
            },
        },
    ]
}


def test_status(fake_runner: FakeRunner, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: "/usr/bin/kubectl")
    fake_runner.stub(["kubectl", "config", "current-context"], stdout="my-ctx\n")
    fake_runner.stub(["kubectl", "get", "nodes"], stdout=json.dumps(_NODES))
    fake_runner.stub(["kubectl", "get", "pods"], stdout=json.dumps(_PODS))
    fake_runner.stub(["kubectl", "cluster-info"], stdout="running")
    status = K3sService(runner=fake_runner).status()
    assert status.available is True
    assert status.context == "my-ctx"
    assert status.nodes[0].ready is True
    assert status.nodes[0].roles == "master"
    assert len(status.failed_pods) == 1
    assert status.failed_pods[0].name == "bad"


def test_unavailable(fake_runner: FakeRunner, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: None)
    status = K3sService(runner=fake_runner).status()
    assert status.available is False


def test_cleanup_completed_jobs(fake_runner: FakeRunner) -> None:
    jobs = {
        "items": [
            {
                "metadata": {"namespace": "default", "name": "done"},
                "status": {"succeeded": 1, "active": 0},
            },
            {
                "metadata": {"namespace": "default", "name": "running"},
                "status": {"active": 1},
            },
        ]
    }
    fake_runner.stub(["kubectl", "get", "jobs"], stdout=json.dumps(jobs))
    deleted = K3sService(runner=fake_runner).cleanup_completed_jobs()
    assert deleted == ["default/done"]
    assert any("delete" in c and "done" in c for c in fake_runner.calls)


# --- version drift (SB-1833) ---------------------------------------------------

LOCAL = ["kubectl", "--context", "rancher-desktop", "version"]
PROD = ["kubectl", "--context", "lke-ctx", "version"]


def _version(major: str, minor: str, git: str) -> str:
    return json.dumps(
        {
            "clientVersion": {"major": "1", "minor": "36", "gitVersion": "v1.36.0"},
            "serverVersion": {"major": major, "minor": minor, "gitVersion": git},
        }
    )


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (_version("1", "32", "v1.32.6+k3s1"), (1, 32, "1.32.6")),
        (_version("1", "36+", "v1.36.6"), (1, 36, "1.36.6")),
        (_version("", "", "v1.36.6-lke.1"), (1, 36, "1.36.6")),
        (_version("1", "30", ""), (1, 30, "1.30")),
    ],
)
def test_server_version_parses(
    fake_runner: FakeRunner, stdout: str, expected: tuple[int, int, str]
) -> None:
    fake_runner.stub(PROD, stdout=stdout)
    version = K3sService(runner=fake_runner).server_version("lke-ctx")
    assert version is not None
    assert (version.major, version.minor, version.release) == expected
    assert fake_runner.calls[-1] == [*PROD, "-o", "json"]


def test_server_version_without_context_uses_current(fake_runner: FakeRunner) -> None:
    fake_runner.stub(["kubectl", "version"], stdout=_version("1", "32", "v1.32.6+k3s1"))
    assert K3sService(runner=fake_runner).server_version(None) is not None
    assert fake_runner.calls[-1] == ["kubectl", "version", "-o", "json"]


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("", 124),  # ShellRunner's timeout result
        (_version("1", "36", "v1.36.6"), 1),  # unreachable server still exits non-zero
        (json.dumps({"clientVersion": {"major": "1", "minor": "36"}}), 0),
        ("not json", 0),
        ("[]", 0),
        (json.dumps({"serverVersion": "v1.36"}), 0),
        (_version("", "", "garbage"), 0),
    ],
)
def test_server_version_none_on_failure(
    fake_runner: FakeRunner, stdout: str, returncode: int
) -> None:
    fake_runner.stub(PROD, stdout=stdout, returncode=returncode)
    assert K3sService(runner=fake_runner).server_version("lke-ctx") is None


def test_server_version_short_timeout() -> None:
    timeouts: list[float | None] = []

    class Recording(FakeRunner):
        def run(
            self,
            command: Sequence[str],
            *,
            check: bool = False,
            timeout: float | None = 60.0,
            mutating: bool = False,
            env: Mapping[str, str] | None = None,
        ) -> CommandResult:
            timeouts.append(timeout)
            return super().run(command, timeout=timeout)

    K3sService(runner=Recording()).server_version("lke-ctx")
    assert timeouts and all(t is not None and t <= 5 for t in timeouts)


def test_release_without_git_version() -> None:
    assert K3sVersion(major=1, minor=36).release == "1.36"


def _check(
    fake_runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local: str | None = None,
    prod: str | None = None,
    rancher: bool = True,
    **config: object,
) -> tuple[HealthStatus, str] | None:
    tools = {"kubectl", "rdctl"} if rancher else {"kubectl"}
    monkeypatch.setattr(
        "janitor.services.k3s.which", lambda name: f"/bin/{name}" if name in tools else None
    )
    local_cmd = LOCAL if rancher else ["kubectl", "version"]
    if local is not None:
        fake_runner.stub(local_cmd, stdout=local)
    else:
        fake_runner.stub(local_cmd, returncode=1)
    if prod is not None:
        fake_runner.stub(PROD, stdout=prod)
    else:
        fake_runner.stub(PROD, returncode=1)
    cfg = K3sConfig(**{"reference_context": "lke-ctx", **config})  # type: ignore[arg-type]
    result = K3sService(runner=fake_runner, config=cfg).version_check()
    return None if result is None else (result.status, result.detail)


V132 = _version("1", "32", "v1.32.6+k3s1")
V135 = _version("1", "35", "v1.35.2+k3s1")
V136 = _version("1", "36+", "v1.36.6")
V137 = _version("1", "37", "v1.37.0+k3s1")


@pytest.mark.parametrize("local", [V136, V135, V137], ids=["equal", "one-behind", "ahead"])
def test_version_check_ok(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, local: str
) -> None:
    result = _check(fake_runner, monkeypatch, local=local, prod=V136)
    assert result is not None
    assert result[0] is HealthStatus.OK
    assert "prod v1.36.6" in result[1]


def test_version_check_warns_with_rancher_hint(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=V132, prod=V136)
    assert result == (
        HealthStatus.WARN,
        "local v1.32.6, prod v1.36.6 — 4 minors behind; rdctl set --kubernetes.version=1.36.6",
    )


def test_version_check_warn_without_rancher_has_no_hint(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=V132, prod=V136, rancher=False)
    assert result == (HealthStatus.WARN, "local v1.32.6, prod v1.36.6 — 4 minors behind")


def test_version_check_respects_lag_setting(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=V135, prod=V136, version_lag_warn=0)
    assert result is not None
    assert result[0] is HealthStatus.WARN
    assert "1 minor behind" in result[1]


@pytest.mark.parametrize(
    ("local", "prod", "status"),
    [
        (_version("1", "40", "v1.40.0"), _version("2", "0", "v2.0.0"), HealthStatus.WARN),
        (_version("2", "0", "v2.0.0"), _version("1", "40", "v1.40.0"), HealthStatus.OK),
    ],
)
def test_version_check_major_mismatch(
    fake_runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    local: str,
    prod: str,
    status: HealthStatus,
) -> None:
    result = _check(fake_runner, monkeypatch, local=local, prod=prod)
    assert result is not None
    assert result[0] is status


def test_version_check_unknown_without_reference(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=V132, prod=V136, reference_context=None)
    assert result is not None
    assert result[0] is HealthStatus.UNKNOWN
    assert "k3s.reference_context" in result[1]
    assert fake_runner.calls == []


def test_version_check_unknown_when_local_unreachable(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=None, prod=V136)
    assert result is not None
    assert result[0] is HealthStatus.UNKNOWN
    assert "local cluster unreachable" in result[1]


def test_version_check_unknown_when_reference_unreachable(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _check(fake_runner, monkeypatch, local=V132, prod=None)
    assert result is not None
    assert result[0] is HealthStatus.UNKNOWN
    assert "`lke-ctx` unreachable" in result[1]


def test_version_check_none_without_kubectl(
    fake_runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("janitor.services.k3s.which", lambda _: None)
    cfg = K3sConfig(reference_context="lke-ctx")
    assert K3sService(runner=fake_runner, config=cfg).version_check() is None
    assert fake_runner.calls == []
