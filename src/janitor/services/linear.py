"""File a Linear ticket for an alert, from jt itself (SB-2333).

SB-2331 put a pre-filled "new issue" link on warn/error alerts, which still left
a person to press Create in Linear. jt now files the issue through Linear's
GraphQL API and the alert links to it.

One ticket per problem per machine: the key is the event's ``kind`` plus the
host, never the dedupe key, which carries the level and would file a second
ticket when a warning escalates. A key whose ticket is still open reuses it; a
completed or canceled ticket lets the next alert file a fresh one. The state is
a small JSON file mapping key -> issue id.

Everything that can fail raises :class:`LinearError`; the notifier catches it
and falls back to the pre-filled link, so an alert is never lost to Linear.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from janitor.logging import get_logger

__all__ = ["API_URL", "LinearError", "LinearFiler", "LinearTicket", "Transport", "http_transport"]

logger = get_logger(__name__)

API_URL = "https://api.linear.app/graphql"

#: Linear workflow state types that mean the ticket is finished with.
_CLOSED_TYPES = frozenset({"completed", "canceled"})

#: (query, variables) -> the response's ``data``. Raises LinearError.
Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


class LinearError(RuntimeError):
    """Linear could not be reached, refused the key, or answered with errors."""


class LinearTicket(BaseModel):
    """An issue jt filed (or found already open) for an alert."""

    id: str
    identifier: str
    url: str
    reused: bool = False


def http_transport(api_key: str, *, timeout: float = 20.0) -> Transport:
    """A transport that POSTs to Linear's API with a personal API key."""

    def post(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            API_URL,
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            raise LinearError(f"Linear API HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LinearError(f"Linear API unreachable: {exc}") from exc
        if payload.get("errors"):
            message = payload["errors"][0].get("message", "unknown error")
            raise LinearError(f"Linear API error: {message}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise LinearError("Linear API returned no data")
        return data

    return post


_ISSUE_STATE = """
query($id: String!) { issue(id: $id) { id identifier url state { type } } }
"""

_TEAM_AND_LABELS = """
query($team: String!, $labels: [String!]) {
  teams(filter: { key: { eq: $team } }) { nodes { id } }
  issueLabels(filter: { name: { in: $labels } }) { nodes { id name team { key } } }
}
"""

_CREATE = """
mutation($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { id identifier url } }
}
"""


class LinearFiler:
    """Find or file the Linear issue for one alert."""

    def __init__(
        self,
        transport: Transport,
        *,
        team: str,
        labels: list[str],
        estimate: int | None,
        state_file: Path,
    ) -> None:
        self.transport = transport
        self.team = team
        self.labels = labels
        self.estimate = estimate
        self.state_file = state_file

    def ticket_for(self, key: str, *, title: str, description: str) -> LinearTicket:
        """The open ticket for ``key``, filing one when there is none."""
        state = self._load()
        known = state.get(key)
        if known:
            existing = self._open_issue(known)
            if existing is not None:
                return existing
        ticket = self._create(title, description)
        state[key] = ticket.id
        self._save(state)
        logger.info("linear.filed", key=key, issue=ticket.identifier)
        return ticket

    def _open_issue(self, issue_id: str) -> LinearTicket | None:
        try:
            data = self.transport(_ISSUE_STATE, {"id": issue_id})
        except LinearError as exc:
            # A deleted issue answers "Entity not found"; anything else is an outage
            # and must not file a duplicate.
            if "not found" in str(exc).lower():
                return None
            raise
        issue = data.get("issue")
        if not issue or (issue.get("state") or {}).get("type") in _CLOSED_TYPES:
            return None
        return LinearTicket(
            id=issue["id"], identifier=issue["identifier"], url=issue["url"], reused=True
        )

    def _create(self, title: str, description: str) -> LinearTicket:
        lookup = self.transport(_TEAM_AND_LABELS, {"team": self.team, "labels": self.labels})
        teams = lookup.get("teams", {}).get("nodes", [])
        if not teams:
            raise LinearError(f"no Linear team with key {self.team!r}")
        # A team label wins over a workspace label of the same name.
        chosen: dict[str, str] = {}
        for label in lookup.get("issueLabels", {}).get("nodes", []):
            team_key = (label.get("team") or {}).get("key")
            if team_key not in (None, self.team):
                continue
            if label["name"] not in chosen or team_key == self.team:
                chosen[label["name"]] = label["id"]
        payload: dict[str, Any] = {
            "teamId": teams[0]["id"],
            "title": title,
            "description": description,
        }
        if chosen:
            payload["labelIds"] = list(chosen.values())
        if self.estimate is not None:
            payload["estimate"] = self.estimate
        data = self.transport(_CREATE, {"input": payload})
        created = data.get("issueCreate") or {}
        issue = created.get("issue")
        if not created.get("success") or not issue:
            raise LinearError("Linear did not create the issue")
        return LinearTicket(id=issue["id"], identifier=issue["identifier"], url=issue["url"])

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            return {}
        except OSError, ValueError:
            logger.warning("linear.state_unreadable", path=str(self.state_file))
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def _save(self, state: dict[str, str]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.state_file)
