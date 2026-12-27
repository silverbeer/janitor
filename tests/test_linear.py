"""jt files the Linear ticket for an alert itself (SB-2333)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from janitor.config import NotifyConfig
from janitor.models.notify import NotifyEvent, NotifyOutcome
from janitor.services.linear import LinearError, LinearFiler
from janitor.services.notify import Notifier
from tests.conftest import FakeRunner

SB = "/bin/sb-notify"
KEY = "lin_api_not_a_real_key"


class FakeLinear:
    """Answers the three operations jt sends, and records them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.states: dict[str, str] = {}
        self.created = 0
        self.fail: str | None = None

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((query, variables))
        if self.fail:
            raise LinearError(self.fail)
        if "issueCreate" in query:
            self.created += 1
            issue_id = f"id-{self.created}"
            self.states[issue_id] = "backlog"
            ident = f"SB-{900 + self.created}"
            url = f"https://linear.app/sb/issue/{ident}"
            issue = {"id": issue_id, "identifier": ident, "url": url}
            return {"issueCreate": {"success": True, "issue": issue}}
        if "teams" in query:
            return {
                "teams": {"nodes": [{"id": "team-sb"}]},
                "issueLabels": {
                    "nodes": [
                        {"id": "l-adhoc", "name": "adhoc", "team": {"key": "SB"}},
                        {"id": "l-jt", "name": "JT", "team": None},
                        {"id": "l-other", "name": "JT", "team": {"key": "QB"}},
                    ]
                },
            }
        issue_id = variables["id"]
        if issue_id not in self.states:
            raise LinearError("Linear API error: Entity not found")
        n = issue_id.split("-")[1]
        return {
            "issue": {
                "id": issue_id,
                "identifier": f"SB-{900 + int(n)}",
                "url": f"https://linear.app/sb/issue/SB-{900 + int(n)}",
                "state": {"type": self.states[issue_id]},
            }
        }

    @property
    def creates(self) -> list[dict[str, Any]]:
        return [v["input"] for q, v in self.calls if "issueCreate" in q]


def _filer(linear: FakeLinear, tmp_path: Path) -> LinearFiler:
    return LinearFiler(
        linear, team="SB", labels=["adhoc", "JT"], estimate=1, state_file=tmp_path / "t.json"
    )


# ---------------------------------------------------------------- LinearFiler


def test_files_one_ticket_with_team_labels_and_estimate(tmp_path: Path) -> None:
    linear = FakeLinear()
    ticket = _filer(linear, tmp_path).ticket_for("jt.doctor.disk:mini", title="t", description="d")
    assert ticket.identifier == "SB-901" and not ticket.reused
    (payload,) = linear.creates
    assert payload["teamId"] == "team-sb"
    assert sorted(payload["labelIds"]) == ["l-adhoc", "l-jt"]  # never another team's label
    assert payload["estimate"] == 1
    assert json.loads((tmp_path / "t.json").read_text()) == {"jt.doctor.disk:mini": "id-1"}


def test_an_open_ticket_is_reused(tmp_path: Path) -> None:
    linear = FakeLinear()
    filer = _filer(linear, tmp_path)
    filer.ticket_for("k", title="t", description="d")
    again = filer.ticket_for("k", title="t", description="d")
    assert again.identifier == "SB-901" and again.reused
    assert linear.created == 1


@pytest.mark.parametrize("closed", ["completed", "canceled"])
def test_a_closed_ticket_lets_the_next_alert_file_anew(tmp_path: Path, closed: str) -> None:
    linear = FakeLinear()
    filer = _filer(linear, tmp_path)
    filer.ticket_for("k", title="t", description="d")
    linear.states["id-1"] = closed
    assert filer.ticket_for("k", title="t", description="d").identifier == "SB-902"


def test_a_deleted_ticket_files_anew(tmp_path: Path) -> None:
    linear = FakeLinear()
    (tmp_path / "t.json").write_text(json.dumps({"k": "gone"}))
    assert _filer(linear, tmp_path).ticket_for("k", title="t", description="d").identifier


def test_an_outage_while_checking_never_files_a_duplicate(tmp_path: Path) -> None:
    linear = FakeLinear()
    filer = _filer(linear, tmp_path)
    filer.ticket_for("k", title="t", description="d")
    linear.fail = "Linear API unreachable: timed out"
    with pytest.raises(LinearError):
        filer.ticket_for("k", title="t", description="d")
    assert linear.created == 1


def test_unknown_team_is_an_error(tmp_path: Path) -> None:
    def no_team(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {"teams": {"nodes": []}, "issueLabels": {"nodes": []}}

    filer = LinearFiler(no_team, team="ZZ", labels=[], estimate=None, state_file=tmp_path / "s")
    with pytest.raises(LinearError, match="ZZ"):
        filer.ticket_for("k", title="t", description="d")


def test_unreadable_state_starts_fresh(tmp_path: Path) -> None:
    (tmp_path / "t.json").write_text("{not json")
    linear = FakeLinear()
    assert _filer(linear, tmp_path).ticket_for("k", title="t", description="d").identifier


# ---------------------------------------------------------------- Notifier


@pytest.fixture
def on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("janitor.services.notify.which", lambda name: f"/bin/{name}")
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)


def _event(level: str = "warn") -> NotifyEvent:
    return NotifyEvent(
        level=level,
        kind="jt.doctor.disk",
        title="Disk (/) 83.0% used on mini",
        body="78 GB free",
        message="<b>💾 Disk</b>",
        hint="jt disk reclaim",
        dedupe_key=f"jt:doctor:mini:disk:{level}",
    )


def _config(tmp_path: Path, **kw: Any) -> NotifyConfig:
    return NotifyConfig(host="mini", linear_state_file=tmp_path / "t.json", **kw)


def _flag(call: list[str], name: str) -> list[str]:
    return [call[i + 1] for i, arg in enumerate(call) if arg == name]


def test_alert_links_the_ticket_jt_filed(on_path: None, tmp_path: Path) -> None:
    fake, linear = FakeRunner(), FakeLinear()
    result = Notifier(fake, _config(tmp_path), linear_transport=linear).send(_event())
    assert result.outcome is NotifyOutcome.SENT
    (call,) = fake.calls
    (message,) = _flag(call, "--message")
    assert message.startswith("<b>💾 Disk</b>\n🎫 Linear: ")
    assert '<a href="https://linear.app/sb/issue/SB-901">SB-901</a> filed' in message
    assert _flag(call, "--button") == ["🎫 Open SB-901=https://linear.app/sb/issue/SB-901"]
    # Plain sinks and old sb-notify versions still get the link.
    assert _flag(call, "--body") == [
        "78 GB free\n\nLinear: SB-901 https://linear.app/sb/issue/SB-901"
    ]
    (payload,) = linear.creates
    assert payload["title"] == "Disk (/) 83.0% used on mini"
    assert "`jt disk reclaim`" in payload["description"]
    assert "`jt.doctor.disk` on mini" in payload["description"]


def test_escalation_reuses_the_same_ticket(on_path: None, tmp_path: Path) -> None:
    """warn -> error changes the dedupe key (news to sb-notify), not the problem."""
    fake, linear = FakeRunner(), FakeLinear()
    notifier = Notifier(fake, _config(tmp_path), linear_transport=linear)
    notifier.send(_event("warn"))
    notifier.send(_event("error"))
    assert linear.created == 1
    (message,) = _flag(fake.calls[1], "--message")
    assert "SB-901</a> already open" in message


def test_clean_run_files_nothing(on_path: None, tmp_path: Path) -> None:
    fake, linear = FakeRunner(), FakeLinear()
    Notifier(fake, _config(tmp_path), linear_transport=linear).send(_event("info"))
    assert linear.calls == [] and "--button" not in fake.calls[0]


def test_linear_down_falls_back_to_the_prefilled_link(on_path: None, tmp_path: Path) -> None:
    fake, linear = FakeRunner(), FakeLinear()
    linear.fail = "Linear API HTTP 500"
    result = Notifier(fake, _config(tmp_path), linear_transport=linear).send(_event())
    assert result.outcome is NotifyOutcome.SENT
    (button,) = _flag(fake.calls[0], "--button")
    assert button.startswith("📋 Create Linear ticket=https://linear.app/team/SB/new?")


def test_linear_file_off_sends_the_prefilled_link(on_path: None, tmp_path: Path) -> None:
    fake, linear = FakeRunner(), FakeLinear()
    config = _config(tmp_path, linear_file=False)
    Notifier(fake, config, linear_transport=linear).send(_event())
    assert linear.calls == []
    assert _flag(fake.calls[0], "--button")[0].startswith("📋 Create Linear ticket=")


def test_dry_run_files_nothing(on_path: None, tmp_path: Path) -> None:
    fake, linear = FakeRunner(dry_run=True), FakeLinear()
    Notifier(fake, _config(tmp_path), linear_transport=linear).send(_event())
    assert linear.calls == [] and fake.calls == []


def test_api_key_is_read_with_op_and_never_reaches_argv(
    on_path: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    linear = FakeLinear()

    def transport(api_key: str, *, timeout: float = 20.0) -> FakeLinear:
        seen.append(api_key)
        return linear

    monkeypatch.setattr("janitor.services.notify.http_transport", transport)
    fake = FakeRunner()
    fake.stub(["op", "read"], stdout=KEY + "\n")
    Notifier(fake, _config(tmp_path)).send(_event())
    op_call, send_call = fake.calls
    assert op_call == ["op", "read", "op://agents/linear_api_key/password"]
    assert seen == [KEY]
    assert KEY not in " ".join(send_call)
    assert linear.created == 1
