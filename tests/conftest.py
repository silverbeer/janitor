"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import pytest

from janitor.models.common import CommandResult
from janitor.services.shell import ShellRunner


class FakeRunner(ShellRunner):
    """A ShellRunner that returns canned results keyed by command prefix.

    Register responses with :meth:`stub`. The longest matching prefix wins.
    """

    def __init__(self, *, dry_run: bool = False) -> None:
        super().__init__(dry_run=dry_run)
        self._stubs: list[tuple[tuple[str, ...], CommandResult]] = []
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        #: Canned exit code returned by :meth:`exec_passthrough`.
        self.exec_code: int = 0

    def stub(
        self,
        prefix: Sequence[str],
        *,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
    ) -> None:
        result = CommandResult(
            command=list(prefix),
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )
        self._stubs.append((tuple(prefix), result))
        # Longest prefix first for specificity.
        self._stubs.sort(key=lambda item: len(item[0]), reverse=True)

    def run(
        self,
        command: Sequence[str],
        *,
        check: bool = False,
        timeout: float | None = 60.0,
        mutating: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        cmd = list(command)
        self.calls.append(cmd)
        if env is not None:
            self.envs.append(dict(env))
        if mutating and self.dry_run:
            return CommandResult(command=cmd, returncode=0)
        for prefix, result in self._stubs:
            if tuple(cmd[: len(prefix)]) == prefix:
                return result.model_copy(update={"command": cmd})
        return CommandResult(command=cmd, returncode=0, stdout="", stderr="")

    def exec_passthrough(
        self, command: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> int:
        cmd = list(command)
        self.calls.append(cmd)
        if env is not None:
            self.envs.append(dict(env))
        return self.exec_code


@pytest.fixture
def fake_runner() -> FakeRunner:
    """Return a fresh FakeRunner."""
    return FakeRunner()


@pytest.fixture
def make_runner() -> Callable[..., FakeRunner]:
    """Return a factory for FakeRunner instances (e.g. dry_run variants)."""

    def factory(*, dry_run: bool = False) -> FakeRunner:
        return FakeRunner(dry_run=dry_run)

    return factory


@pytest.fixture(autouse=True)
def _isolated_user_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let a test read the machine's real ~/.config/janitor/config.toml.

    A real `[notify]` section once made CLI tests try `op read` (SB-1990).
    Tests that need a config write their own under this XDG_CONFIG_HOME.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))


@pytest.fixture(autouse=True)
def _isolated_git_state(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let a test read or write the machine's real `jt git` state file."""
    state = tmp_path_factory.mktemp("git-state") / "git-prune.json"
    monkeypatch.setenv("JANITOR_GIT__STATE_FILE", str(state))
    k3s_state = tmp_path_factory.mktemp("k3s-state") / "k3s-maintain.json"
    monkeypatch.setenv("JANITOR_K3S__STATE_FILE", str(k3s_state))


@pytest.fixture(autouse=True)
def _isolated_cargo_roots(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let `jt doctor` or `reclaim` size the machine's real ~/gitrepos (SB-2064)."""
    empty = tmp_path_factory.mktemp("cargo-roots")
    monkeypatch.setenv("JANITOR_DISK__CARGO_ROOTS", f'["{empty}"]')


@pytest.fixture(autouse=True)
def _no_linear_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches Linear: the real transport refuses (SB-2333)."""
    from janitor.services import linear, notify

    def refuse(api_key: str, *, timeout: float = 20.0) -> linear.Transport:
        def post(query: str, variables: dict[str, object]) -> dict[str, object]:
            raise linear.LinearError("tests never reach Linear")

        return post

    monkeypatch.setattr(notify, "http_transport", refuse)
