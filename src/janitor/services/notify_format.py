"""How a jt alert looks (SB-2331): the message sb-notify sends, and its ticket link.

sb-notify takes a pre-rendered message in Telegram's HTML subset (b, i, code,
pre, a, blockquote, plus ``<hr>`` for a section break) and converts it for each
platform. In Slack a first line that is bold and nothing else becomes the header
block, and each ``<hr>`` a divider. jt therefore writes HTML once, here, and
never learns Slack's markup.

Everything here is pure: text in, text out. No I/O, so every layout is a test.
"""

from __future__ import annotations

import html
import re
from datetime import datetime
from urllib.parse import urlencode

__all__ = [
    "doctor_message",
    "hint_for",
    "linear_ticket_url",
    "maintain_message",
    "split_hint",
    "ticket_description",
    "ticket_line",
    "usage_bar",
]

#: Emoji per doctor row, by slug prefix. First match wins; the default is 🩺.
_ICONS: tuple[tuple[str, str], ...] = (
    ("disk", "💾"),
    ("docker", "🐳"),
    ("k3s", "☸️"),
    ("kubernetes", "☸️"),
    ("git", "🌿"),
    ("rust", "🦀"),
    ("supabase", "🗄️"),
    ("homebrew", "🍺"),
)

#: What to run next, by doctor row slug, when the row's detail does not say.
_HINTS: dict[str, str] = {
    "disk": "jt disk reclaim",
    "docker-build-cache": "jt --yes docker maintain",
    "k3s-build-cache": "jt --yes k3s maintain",
    "k3s-upkeep": "jt k3s schedule status",
    "git-hygiene": "jt git audit",
    "rust-build-output": "jt --dry-run disk cargo-clean",
}

_LEVEL_LINE = {
    "info": "✅",
    "warn": "⚠️ Warning",
    "error": "🚨 Error",
    "critical": "🚨 Critical",
}

#: A detail that ends in ``— `command``` carries its own next step.
_TRAILING_HINT = re.compile(r"\s+—\s+`([^`]+)`\s*$")
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_BAR_WIDTH = 20


def _e(text: str) -> str:
    return html.escape(text, quote=False)


def icon_for(slug: str) -> str:
    """The emoji a doctor row's heading carries."""
    return next((icon for prefix, icon in _ICONS if slug.startswith(prefix)), "🩺")


def split_hint(detail: str) -> tuple[str, str | None]:
    """``"40 GB — `jt x`"`` → ``("40 GB", "jt x")``. A detail with no hint is kept whole."""
    match = _TRAILING_HINT.search(detail)
    if match is None:
        return detail, None
    return detail[: match.start()], match.group(1)


def hint_for(slug: str, detail: str) -> str | None:
    """The command to suggest: the detail's own, else the row's default, else none."""
    return split_hint(detail)[1] or _HINTS.get(slug)


def usage_bar(label: str | None) -> str | None:
    """``"83.0% used"`` → a 20-cell bar, or None when the label holds no percentage."""
    if not label:
        return None
    match = _PERCENT.search(label)
    if match is None:
        return None
    percent = min(max(float(match.group(1)), 0.0), 100.0)
    filled = round(percent / 100 * _BAR_WIDTH)
    return "█" * filled + "░" * (_BAR_WIDTH - filled) + f" {percent:.0f}%"


#: What a suggested command does, for the ones jt suggests by name (SB-2332).
#: "Next:" read as an order even for a command that only reports.
_HINT_LABELS: dict[str, str] = {
    "jt disk reclaim": "🔍 See what can be freed",
    "jt git audit": "🔍 See what needs review",
    "jt k3s schedule status": "🔍 Check the schedule",
}


def hint_label(command: str) -> str:
    """How an alert introduces `command`: 🔍 when it only looks, 🧹 when it deletes."""
    if command in _HINT_LABELS:
        return _HINT_LABELS[command]
    if command.startswith("tail "):
        return "📜 Read the log"
    if "--dry-run" in command:
        return "🔍 Preview the cleanup"
    if "--yes" in command:
        return "🧹 Free it"
    return "🔍 Look into it"


def _footer(hint: str | None) -> list[str]:
    return ["<hr>", f"{hint_label(hint)}: <code>{_e(hint)}</code>"] if hint else []


def doctor_message(
    *,
    name: str,
    slug: str,
    level: str,
    status_text: str,
    detail: str,
    label: str | None,
    host: str,
) -> str:
    """The message for one doctor row that needs attention."""
    body, _ = split_hint(detail)
    heading = f"{icon_for(slug)} {name} · {status_text}"
    lines = [f"<b>{_e(heading)}</b>", f"{_LEVEL_LINE.get(level, level)} on <b>{_e(host)}</b>"]
    bar = usage_bar(label)
    if bar is not None:
        lines.append(f"<code>{bar}</code>")
    if body:
        lines.append(_e(body))
    return "\n".join([*lines, *_footer(hint_for(slug, detail))])


def maintain_message(
    *,
    what: str,
    icon: str,
    host: str,
    freed: str | None,
    summary: str,
    failures: list[str],
    extra: str = "",
    log_file: str | None = None,
) -> str:
    """The message for one scheduled maintain run, clean or failed."""
    if failures:
        heading = f"🚨 {what} failed · {len(failures)} failure(s)"
        lines = [
            f"<b>{_e(heading)}</b>",
            f"on <b>{_e(host)}</b>",
            f"<pre>{_e(chr(10).join(failures))}</pre>",
            "<hr>",
            _e(summary),
        ]
        hint = f"tail -50 {log_file}" if log_file else None
        return "\n".join([*lines, *_footer(hint)])
    heading = f"{icon} {what} · {freed} freed" if freed else f"{icon} {what} · done"
    lines = [f"<b>{_e(heading)}</b>", f"✅ Done on <b>{_e(host)}</b>", _e(summary)]
    if extra:
        lines.append(f"<i>{_e(extra)}</i>")
    return "\n".join(lines)


def ticket_description(
    *, body: str, kind: str, host: str, hint: str | None, now: datetime | None = None
) -> str:
    """The Linear issue description for an alert (Markdown), filed or pre-filled."""
    when = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    parts = [body.strip()] if body.strip() else []
    if hint:
        parts.append(f"Suggested next step: `{hint}`")
    parts.append(f"From jt alert `{kind}` on {host}, {when}.")
    return "\n\n".join(parts)


def ticket_line(identifier: str, url: str, *, reused: bool) -> str:
    """The message line that links the alert's ticket (SB-2333)."""
    verb = "already open" if reused else "filed"
    return f'🎫 Linear: <a href="{html.escape(url)}">{_e(identifier)}</a> {verb}'


def linear_ticket_url(
    *,
    team: str,
    title: str,
    body: str,
    kind: str,
    host: str,
    hint: str | None,
    labels: list[str],
    estimate: int | None,
    now: datetime | None = None,
) -> str:
    """A pre-filled "new issue" link (https://linear.app/docs/create-new-issue-urls).

    The fallback when jt cannot file the ticket itself (SB-2333): no API key,
    Linear down. Nothing is filed until a person presses Create in Linear.
    """
    description = ticket_description(body=body, kind=kind, host=host, hint=hint, now=now)
    query: dict[str, str] = {"title": title, "description": description}
    if labels:
        query["labels"] = ",".join(labels)
    if estimate is not None:
        query["estimate"] = str(estimate)
    return f"https://linear.app/team/{team}/new?{urlencode(query)}"
