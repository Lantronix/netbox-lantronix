# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Chat events, Slack and Teams bodies, settings and delivery (no database, no network)."""

import logging

import pytest

from netbox_lantronix.percepxion.chat import (
    MAX_POSTS,
    ChatConfigError,
    ChatEvent,
    PortView,
    Poster,
    Target,
    drift_event,
    port_events,
    port_number,
    render_slack,
    render_teams,
    targets,
)

WHEN = "2026-12-18T14:03:00Z"
CISCO = dict(model="WS-C3560CG-8TC-S", serial="FOC1", hostname="lab-access-sw1", state="Managed")


def view(port=14, attached=True, **kw):
    fields = {**CISCO, **kw} if attached else {"state": "Disconnected", **kw}
    return PortView("SLC9016-16E", port, attached, **fields)


def test_slack_body_matches_the_contract_example():
    (ev,) = port_events({1: view(attached=False)}, {1: view()}, "Nautobot", WHEN)
    assert render_slack(ev) == {
        "text": "New device on port 14: SLC9016-16E port 14, WS-C3560CG-8TC-S, lab-access-sw1 "
        "(Managed)",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "New device on port 14"}},
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*SLC:* SLC9016-16E\n*Port:* 14\n*Model:* WS-C3560CG-8TC-S\n"
                    "*Hostname:* lab-access-sw1\n*State:* Managed",
                    "verbatim": True,
                },
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": "via Nautobot \u00b7 14:03 UTC"}],
            },
        ],
    }


def test_kinds_follow_the_attached_flag_and_identity():
    before = {
        1: view(1, attached=False),
        2: view(2),
        3: view(3),
        4: view(4),
        5: view(5, state="Identified"),
    }
    after = {
        1: view(1),
        2: view(2, attached=False),
        3: view(3, serial="FOC2", hostname="new-sw"),
        4: view(4),
        5: view(5),  # state flip while attached: not posted
        6: view(6),  # no before view: a baseline, not posted
    }
    events = port_events(before, after, "NetBox", WHEN)
    assert [(e.port, e.kind) for e in events] == [(1, "attached"), (2, "detached"), (3, "changed")]
    detached = events[1]
    assert (detached.hostname, detached.state) == ("lab-access-sw1", "Disconnected")


def test_device_values_are_escaped_and_cut():
    hostile = view(hostname="<!channel> & *bold* " + "x" * 200)
    (ev,) = port_events({1: view(attached=False)}, {1: hostile}, "NetBox", WHEN)
    slack = render_slack(ev)
    text = slack["blocks"][1]["text"]["text"]
    assert "&lt;!channel&gt; &amp;" in text and "<!channel>" not in slack["text"]
    teams = render_teams(ev)["attachments"][0]["content"]["body"][1]["facts"]
    hostname = dict((f["title"], f["value"]) for f in teams)["Hostname"]
    assert hostname.startswith("<\\!channel\\> & \\*bold\\*") and len(hostname) < 120


def test_teams_card_shape():
    (ev,) = port_events({1: view(attached=False)}, {1: view()}, "NetBox", WHEN)
    body = render_teams(ev)
    att = body["attachments"][0]
    assert body["type"] == "message"
    assert att["contentType"] == "application/vnd.microsoft.card.adaptive"
    card = att["content"]
    assert (card["type"], card["version"]) == ("AdaptiveCard", "1.4")
    assert [b["type"] for b in card["body"]] == ["TextBlock", "FactSet", "TextBlock"]
    assert [f["title"] for f in card["body"][1]["facts"]] == [
        "SLC",
        "Port",
        "Model",
        "Hostname",
        "State",
    ]


def test_drift_messages():
    opened = drift_event(
        True, "NetBox", "SLC-A", 3, "different_device", "edge-01 Console", "edge-02", "", WHEN
    )
    slack = render_slack(opened)
    assert slack["blocks"][0]["text"]["text"] == "Cable drift on port 3"
    assert "*Drift:* Cabled to a different device" in slack["blocks"][1]["text"]["text"]
    resolved = drift_event(
        False, "NetBox", "SLC-A", 3, "disconnected", "edge-01 Console", "Disconnected", "2h 5m"
    )
    facts = render_teams(resolved)["attachments"][0]["content"]["body"][1]["facts"]
    assert facts[-1] == {"title": "Lasted", "value": "2h 5m"}


def test_percepxion_drift_messages_name_both_sides():
    opened = drift_event(True, "NetBox", "SLC-A", 3, "percepxion_state", "Managed", "Disconnected")
    slack = render_slack(opened)
    assert slack["blocks"][0]["text"]["text"] == "Percepxion out of step on port 3"
    lines = slack["blocks"][1]["text"]["text"]
    assert "*Percepxion shows:* Managed" in lines and "*SLC shows:* Disconnected" in lines
    resolved = drift_event(
        False, "NetBox", "SLC-A", 3, "percepxion_state", "Managed", "Disconnected", "15m"
    )
    assert resolved.kind == "px_drift_resolved"
    facts = render_teams(resolved)["attachments"][0]["content"]["body"][1]["facts"]
    assert facts[-1] == {"title": "Lasted", "value": "15m"}


def test_port_number():
    assert (port_number("Port-07"), port_number("Port-48"), port_number("Console")) == (
        7,
        48,
        None,
    )


def test_targets_validation_never_echoes_the_url():
    assert targets(None) == []
    assert targets([{"format": "Teams", "url": "https://example.com/hook"}]) == [
        Target("teams", "https://example.com/hook")
    ]
    for bad in (
        "https://example.com",
        [{"format": "email", "url": "https://example.com/x"}],
        [{"format": "slack", "url": "http://hooks.example.com/SECRET"}],
        ["https://example.com"],
    ):
        with pytest.raises(ChatConfigError) as exc:
            targets(bad)
        assert "SECRET" not in str(exc.value)


class Recorder:
    def __init__(self, statuses=()):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body):
        self.calls.append((url, body))
        return self.statuses.pop(0) if self.statuses else 200


def event(port=1):
    return ChatEvent("attached", "NetBox", "SLC-A", port, occurred_at=WHEN)


def test_poster_retries_once_and_never_logs_the_url(caplog):
    sender, sleeps = Recorder([500, 500, 200]), []
    poster = Poster(
        [Target("slack", "https://hooks.example.com/SECRET")], "NetBox", sender, sleeps.append
    )
    with caplog.at_level(logging.WARNING):
        result = poster.post([event(1), event(2)])
    assert result == {"posted": 1, "failed": 1}
    assert len(sender.calls) == 3 and sleeps == [5.0]
    assert "SECRET" not in caplog.text and "500" in caplog.text


def test_poster_survives_exceptions():
    def boom(url, body):
        raise ConnectionError("down")

    poster = Poster([Target("teams", "https://x.example.com/h")], "NetBox", boom, lambda s: None)
    assert poster.post([event()]) == {"posted": 0, "failed": 1}


def test_poster_caps_a_burst_with_a_summary():
    sender = Recorder()
    poster = Poster([Target("slack", "https://h.example.com/a")], "NetBox", sender, lambda s: None)
    result = poster.post([event(n) for n in range(1, 31)])
    assert result["posted"] == MAX_POSTS
    assert sender.calls[-1][1] == {
        "text": "11 more console port changes in this NetBox sync; see its job log"
    }


def test_nothing_to_post_sends_nothing():
    sender = Recorder()
    assert Poster([], "NetBox", sender).post([event()]) == {"posted": 0, "failed": 0}
    assert Poster([Target("slack", "https://h.example.com/a")], "NetBox", sender).post([]) == {
        "posted": 0,
        "failed": 0,
    }
    assert sender.calls == []
