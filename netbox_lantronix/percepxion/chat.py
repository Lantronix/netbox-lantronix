# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Chat messages for console port changes and drift, for Slack and Microsoft Teams.

A sync reads each SLC port's attached-device facts before and after it writes (``PortView``);
``port_events`` turns the differences worth a message into ``ChatEvent`` records, and drift that
opens or resolves adds its own. ``render_slack`` and ``render_teams`` build incoming-webhook
bodies; ``Poster`` sends them. No ORM imports.

Message format (chat message contract v1): one title, one fact per line, a context line. Values
reported by attached devices are untrusted: they're cut to 100 characters, and escaped for
Slack mrkdwn and for the Markdown Teams renders in Adaptive Card text.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

VALUE_MAX = 100
MAX_POSTS = 20  # per sync run; anything beyond becomes one summary message
RETRY_DELAY = 5.0
TIMEOUT = 10
FORMATS = ("slack", "teams")

PORT_KINDS = ("attached", "changed", "detached")
DRIFT_KINDS = ("drift_opened", "drift_resolved", "px_drift_opened", "px_drift_resolved")
TITLES = {
    "attached": "New device on port {port}",
    "changed": "Different device on port {port}",
    "detached": "Device removed from port {port}",
    "drift_opened": "Cable drift on port {port}",
    "drift_resolved": "Cable drift resolved on port {port}",
    "px_drift_opened": "Percepxion out of step on port {port}",
    "px_drift_resolved": "Percepxion back in step on port {port}",
}
DRIFT_LABELS = {
    "disconnected": "Cabled, SLC reports Disconnected",
    "not_recorded": "Device reported, no cable recorded",
    "different_device": "Cabled to a different device",
    "percepxion_state": "Percepxion and the SLC show different states",
    "percepxion_device": "Percepxion and the SLC show different devices",
}
# Row labels for the two sides of a drift: cable drift compares the source of truth with what
# the SLC reports through Percepxion; Percepxion drift compares Percepxion with the SLC itself.
DRIFT_SIDES = {
    "percepxion_state": ("Percepxion shows", "SLC shows"),
    "percepxion_device": ("Percepxion shows", "SLC shows"),
}

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PortView:
    """What the source of truth holds for one SLC port at one moment."""

    slc: str
    port: int
    attached: bool
    model: str = ""
    serial: str = ""
    hostname: str = ""
    state: str = ""
    make: str = ""

    def identity(self) -> tuple[str, str, str]:
        return (self.model, self.serial, self.hostname)


@dataclass(frozen=True)
class ChatEvent:
    kind: str
    source: str  # "NetBox" or "Nautobot", shown in the message
    slc: str
    port: int
    model: str = ""
    hostname: str = ""
    state: str = ""
    occurred_at: str = ""  # RFC 3339 UTC
    link: str = ""
    drift: str = ""  # drift kind, for drift events
    recorded: str = ""
    reported: str = ""
    lasted: str = ""


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def short_duration(delta) -> str:
    """'3d 4h', '2h 5m', '7m', '40s'."""
    seconds = max(int(delta.total_seconds()), 0)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def port_number(name) -> int | None:
    """``Port-07`` -> 7. None for anything that isn't a numbered port."""
    match = re.fullmatch(r"Port-0*(\d{1,3})", str(name or ""))
    return int(match.group(1)) if match else None


def port_events(
    before: Mapping, after: Mapping, source: str, occurred_at: str | None = None
) -> list[ChatEvent]:
    """Attached, changed and detached ports, keyed alike in ``before`` and ``after``.

    A port with no ``before`` view is a baseline (its console server was just added), not a
    change, so a first sync posts nothing. State flips while attached, last-seen refreshes and
    label edits aren't posted."""
    when = occurred_at or now_iso()
    out = []
    for key, now in after.items():
        was = before.get(key)
        if was is None:
            continue
        if not was.attached and now.attached:
            kind, shown = "attached", now
        elif was.attached and not now.attached:
            kind, shown = "detached", was  # the device that was there
        elif was.attached and now.attached and was.identity() != now.identity():
            kind, shown = "changed", now
        else:
            continue
        out.append(
            ChatEvent(kind, source, now.slc, now.port, shown.model, shown.hostname, now.state, when)
        )
    return sorted(out, key=lambda e: (e.slc, e.port, e.kind))


def drift_event(
    opened: bool,
    source: str,
    slc: str,
    port: int,
    drift: str,
    recorded: str,
    reported: str,
    lasted: str = "",
    occurred_at: str | None = None,
) -> ChatEvent:
    prefix = "px_" if drift in DRIFT_SIDES else ""
    return ChatEvent(
        prefix + ("drift_opened" if opened else "drift_resolved"),
        source,
        slc,
        port,
        occurred_at=occurred_at or now_iso(),
        drift=drift,
        recorded=recorded,
        reported=reported,
        lasted=lasted,
    )


def _s(value) -> str:
    return "" if value is None else str(value)


def _cut(value) -> str:
    text = " ".join(_s(value).split())
    return text if len(text) <= VALUE_MAX else text[: VALUE_MAX - 1] + "\u2026"


def _slack_esc(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_TEAMS_MD = re.compile(r"([\\`*_~\[\]()#>!|])")
_TEAMS_LIST = re.compile(r"^(\s*)([-+]|\d+\.)(\s)")


def markdown_esc(value: str) -> str:
    """Backslash-escape Markdown, as Adaptive Cards and notes render it, so a device-supplied
    value can't add links or formatting."""
    return _TEAMS_LIST.sub(r"\1\\\2\3", _TEAMS_MD.sub(r"\\\1", _s(value)))


def title(ev: ChatEvent) -> str:
    return TITLES[ev.kind].format(port=ev.port)


def facts(ev: ChatEvent) -> list[tuple[str, str]]:
    if ev.kind in DRIFT_KINDS:
        rows = [
            ("SLC", ev.slc),
            ("Port", str(ev.port)),
            ("Drift", DRIFT_LABELS.get(ev.drift, ev.drift)),
            (DRIFT_SIDES.get(ev.drift, ("Recorded", "Reported"))[0], ev.recorded),
            (DRIFT_SIDES.get(ev.drift, ("Recorded", "Reported"))[1], ev.reported),
        ]
        if ev.kind.endswith("drift_resolved"):
            rows.append(("Lasted", ev.lasted))
    else:
        rows = [
            ("SLC", ev.slc),
            ("Port", str(ev.port)),
            ("Model", ev.model),
            ("Hostname", ev.hostname),
            ("State", ev.state),
        ]
    return [(k, _cut(v) or "unknown") for k, v in rows]


def _hhmm(iso: str) -> str:
    try:
        return (
            datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC).strftime("%H:%M UTC")
        )
    except ValueError:
        return ""


def fallback(ev: ChatEvent) -> str:
    slc = _cut(ev.slc) or "unknown"
    if ev.kind in DRIFT_KINDS:
        label = DRIFT_LABELS.get(ev.drift, ev.drift)
        return f"{title(ev)}: {slc} port {ev.port}, {label}"
    return (
        f"{title(ev)}: {slc} port {ev.port}, {_cut(ev.model) or 'unknown model'}, "
        f"{_cut(ev.hostname) or 'unknown hostname'} ({_cut(ev.state) or 'unknown'})"
    )


def context_line(ev: ChatEvent) -> str:
    parts = [f"via {ev.source}"]
    when = _hhmm(ev.occurred_at)
    if when:
        parts.append(when)
    return " \u00b7 ".join(parts)


def render_slack(ev: ChatEvent) -> dict:
    lines = "\n".join(f"*{k}:* {_slack_esc(v)}" for k, v in facts(ev))
    ctx = _slack_esc(context_line(ev))
    if ev.link:
        ctx += f" \u00b7 <{ev.link}|View>"
    return {
        "text": _slack_esc(fallback(ev)),
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": _cut(title(ev))[:150]}},
            # verbatim: Slack would turn a URL in a device's own name into a link.
            {"type": "section", "text": {"type": "mrkdwn", "text": lines, "verbatim": True}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": ctx}]},
        ],
    }


def render_teams(ev: ChatEvent) -> dict:
    body = [
        {
            "type": "TextBlock",
            "text": markdown_esc(_cut(title(ev))),
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        },
        {
            "type": "FactSet",
            "facts": [{"title": markdown_esc(k), "value": markdown_esc(v)} for k, v in facts(ev)],
        },
        {
            "type": "TextBlock",
            "text": markdown_esc(context_line(ev)),
            "isSubtle": True,
            "size": "Small",
            "wrap": True,
        },
    ]
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if ev.link:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "View", "url": ev.link}]
    return {
        "type": "message",
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
        ],
    }


def summary_body(fmt: str, count: int, source: str) -> dict:
    text = f"{count} more console port changes in this {source} sync; see its job log"
    if fmt == "teams":
        card = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": [{"type": "TextBlock", "text": text, "wrap": True}],
        }
        return {
            "type": "message",
            "attachments": [
                {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
            ],
        }
    return {"text": text}


class ChatConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    format: str
    url: str


def targets(raw) -> list[Target]:
    """Validated chat webhooks from settings: a list of ``{"format": "slack"|"teams",
    "url": "https://..."}``. Raises ChatConfigError naming the entry, never the URL."""
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list | tuple):
        raise ChatConfigError("chat_webhooks must be a list")
    out = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ChatConfigError(f"chat_webhooks[{i}] must be a mapping")
        fmt = str(entry.get("format") or "").lower()
        if fmt not in FORMATS:
            raise ChatConfigError(f"chat_webhooks[{i}].format must be slack or teams")
        url = str(entry.get("url") or "")
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ChatConfigError(f"chat_webhooks[{i}].url must be an https:// URL")
        out.append(Target(fmt, url))
    return out


Sender = Callable[[str, dict], int]  # (url, json body) -> HTTP status


def requests_sender(url: str, body: dict) -> int:
    import requests

    response = requests.post(url, json=body, timeout=TIMEOUT, allow_redirects=False)
    return response.status_code


class Poster:
    """Posts events to every target. A failed post is logged with its HTTP status only (the URL
    is a credential) and retried once; nothing raises to the sync."""

    def __init__(
        self,
        chat_targets: Iterable[Target],
        source: str,
        sender: Sender | None = None,
        sleep: Callable[[float], None] | None = None,
        logger: logging.Logger | None = None,
    ):
        self.targets = list(chat_targets)
        self.source = source
        self.sender = sender
        self.sleep = sleep
        self.log = logger or log

    def _send(self, target: Target, body: dict) -> bool:
        for attempt in (1, 2):
            try:
                status = (self.sender or requests_sender)(target.url, body)
            except Exception as exc:  # noqa: BLE001 - a chat outage must never fail a sync
                status = type(exc).__name__
            if isinstance(status, int) and 200 <= status < 300:
                return True
            self.log.warning(f"{target.format} chat post failed ({status}), attempt {attempt}")
            if attempt == 1:
                (self.sleep or time.sleep)(RETRY_DELAY)
        return False

    def post(self, events: Iterable[ChatEvent]) -> dict:
        events = list(events)
        sent = failed = 0
        if not self.targets or not events:
            return {"posted": 0, "failed": 0}
        shown = events if len(events) <= MAX_POSTS else events[: MAX_POSTS - 1]
        rest = len(events) - len(shown)
        for target in self.targets:
            render = render_teams if target.format == "teams" else render_slack
            bodies = [render(ev) for ev in shown]
            if rest:
                bodies.append(summary_body(target.format, rest, self.source))
            for body in bodies:
                if self._send(target, body):
                    sent += 1
                else:
                    failed += 1
        return {"posted": sent, "failed": failed}
