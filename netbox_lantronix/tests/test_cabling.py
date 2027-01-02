# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Cable decisions from SLC port reports (no database)."""

from datetime import UTC, datetime, timedelta

import pytest

from netbox_lantronix.percepxion.cabling import (
    OTHER,
    ConsolePortRef,
    Create,
    Delete,
    Drift,
    ObservedPort,
    Target,
    parse_remove_after,
    plan_cables,
)


def port(n, state="Disconnected", attached=False, serial="", hostname=""):
    return ObservedPort("slc", f"p{n}", state, attached, serial, hostname, f"SLC Port-{n:02d}")


CISCO = Target("cisco", "edge-switch-01", "FOC1234X0AB", (ConsolePortRef("cisco-con", "Console"),))
EMG = Target("emg", "emg-01", "0080A3EMG", (ConsolePortRef("emg-con", "Console", "p5"),))


def test_recabled_booth_moves_the_cisco_and_drops_disconnected_cables():
    """The 2026-11-17 re-cabling: Cisco moved from port 14 to 3, EMG stays on 5 unidentified,
    the old seed cables on ports 1, 3 and 4 point at devices no longer there."""
    cisco = Target(
        "cisco", "edge-switch-01", "FOC1234X0AB", (ConsolePortRef("cisco-con", "Console", "p14"),)
    )
    observed = [
        port(1),
        port(3, "Managed", True, "FOC1234X0AB", "edge-switch-01"),
        port(4),
        port(5, "Unidentified"),
        port(14),
    ]
    cables = {
        "p1": "dvt1-con",
        "p3": "firewall-con",
        "p4": "switch-con",
        "p5": "emg-con",
        "p14": "cisco-con",
    }
    plan = plan_cables(observed, cables, [cisco, EMG])
    assert {(d.port, d.reason) for d in plan.deletes} == {
        ("p1", "disconnected"),
        ("p3", "replaced"),
        ("p4", "disconnected"),
        ("p14", "moved"),
    }
    assert plan.creates == [
        Create("p3", "cisco", "cisco-con", "SLC Port-03", "edge-switch-01", "serial")
    ]
    assert "p5" not in {d.port for d in plan.deletes}  # unidentified, not disconnected


def test_correct_cable_is_left_alone():
    cisco = Target(
        "cisco", "edge-switch-01", "FOC1234X0AB", (ConsolePortRef("cisco-con", "Console", "p3"),)
    )
    plan = plan_cables(
        [port(3, "Managed", True, "FOC1234X0AB", "edge-switch-01")], {"p3": "cisco-con"}, [cisco]
    )
    assert plan.is_empty() and plan.unchanged == 1 and not plan.findings


def test_only_disconnected_deletes():
    for state in ("Identifying", "Unidentified", "Authenticating", "Unknown", ""):
        plan = plan_cables([port(5, state)], {"p5": "emg-con"}, [EMG])
        assert plan.deletes == [], state


def test_attached_but_not_yet_named_changes_nothing():
    plan = plan_cables([port(3, "Authenticating", True)], {"p3": "firewall-con"}, [CISCO])
    assert plan.is_empty() and not plan.findings


def test_hostname_match_when_serial_unknown():
    plan = plan_cables([port(3, "Managed", True, "", "EDGE-SWITCH-01")], {}, [CISCO])
    assert plan.creates[0].matched_on == "hostname"


def test_serial_wins_over_hostname():
    renamed = Target("cisco2", "renamed", "FOC1234X0AB", (ConsolePortRef("c2", "Console"),))
    same_name = Target("other", "edge-switch-01", "XYZ", (ConsolePortRef("other-con", "Console"),))
    plan = plan_cables(
        [port(3, "Managed", True, "FOC1234X0AB", "edge-switch-01")], {}, [renamed, same_name]
    )
    assert plan.creates[0].target == "cisco2" and plan.creates[0].matched_on == "serial"


def test_unmatched_and_ambiguous_are_findings_only():
    plan = plan_cables([port(3, "Managed", True, "NOPE", "nobody")], {"p3": "x"}, [CISCO])
    assert plan.is_empty() and [f.kind for f in plan.findings] == ["attached_unmatched"]
    twins = [CISCO, Target("c2", "b", "FOC1234X0AB", (ConsolePortRef("c2c", "Console"),))]
    plan = plan_cables([port(3, "Managed", True, "FOC1234X0AB")], {}, twins)
    assert plan.is_empty() and [f.kind for f in plan.findings] == ["attached_ambiguous"]


def test_console_port_choice():
    two = Target("d", "d", "S1", (ConsolePortRef("a", "con1"), ConsolePortRef("b", "con2")))
    plan = plan_cables([port(3, "Managed", True, "S1")], {}, [two])
    assert plan.is_empty() and plan.findings[0].kind == "console_port_unclear"
    named = Target("d", "d", "S1", (ConsolePortRef("a", "aux"), ConsolePortRef("b", "Console")))
    assert plan_cables([port(3, "Managed", True, "S1")], {}, [named]).creates[0].console_port == "b"
    none = Target("d", "d", "S1", ())
    assert plan_cables([port(3, "Managed", True, "S1")], {}, [none]).findings[0].kind == (
        "console_port_unclear"
    )


def test_console_port_cabled_outside_the_sync_is_never_touched():
    elsewhere = Target("d", "d", "S1", (ConsolePortRef("dc", "Console", "other-slc-port"),))
    plan = plan_cables([port(3, "Managed", True, "S1")], {}, [elsewhere])
    assert plan.is_empty() and plan.findings[0].kind == "console_port_cabled_elsewhere"
    panel = Target("d", "d", "S1", (ConsolePortRef("dc", "Console", OTHER),))
    assert plan_cables([port(3, "Managed", True, "S1")], {}, [panel]).is_empty()


def test_patch_panel_cable_on_slc_port_is_never_deleted():
    plan = plan_cables([port(7)], {"p7": OTHER}, [])
    assert plan.is_empty() and plan.findings[0].kind == "port_cabled_elsewhere"


def test_same_device_on_two_ports_creates_one_cable():
    plan = plan_cables(
        [port(3, "Managed", True, "FOC1234X0AB"), port(9, "Managed", True, "FOC1234X0AB")],
        {},
        [CISCO],
    )
    assert len(plan.creates) == 1
    assert [f.kind for f in plan.findings] == ["duplicate_attachment"]


def test_moved_and_disconnected_delete_once():
    cisco = Target("cisco", "e", "S1", (ConsolePortRef("cc", "Console", "p14"),))
    plan = plan_cables([port(14), port(3, "Managed", True, "S1")], {"p14": "cc"}, [cisco])
    assert plan.deletes == [Delete("p14", "moved", "SLC Port-03")]


def test_hostname_only_match_never_removes_a_cable():
    """A device reports its own hostname, so a hostname match alone may only fill free ports."""
    moved = Target("cisco", "edge-switch-01", "", (ConsolePortRef("cc", "Console", "p14"),))
    observed = [port(14), port(3, "Managed", True, "", "edge-switch-01")]
    plan = plan_cables(observed, {"p14": "cc", "p3": "firewall-con"}, [moved])
    assert plan.creates == []
    assert {d.port for d in plan.deletes} == {"p14"}  # only because port 14 is Disconnected
    assert "hostname_only_match" in [f.kind for f in plan.findings]


def test_a_device_claim_never_pulls_a_cable_off_a_port_still_in_use():
    """The serial is the attached device's own claim: a move needs the old port Disconnected."""
    cisco = Target("cisco", "e", "S1", (ConsolePortRef("cc", "Console", "p14"),))
    observed = [port(14, "Authenticating", True), port(3, "Managed", True, "S1")]
    plan = plan_cables(observed, {"p14": "cc"}, [cisco])
    assert plan.is_empty()
    assert [f.kind for f in plan.findings] == ["still_reported_elsewhere"]


def test_drift_lists_every_difference_from_the_recabled_booth():
    cisco = Target(
        "cisco", "edge-switch-01", "FOC1234X0AB", (ConsolePortRef("cisco-con", "Console", "p14"),)
    )
    observed = [
        port(1),
        port(3, "Managed", True, "FOC1234X0AB", "edge-switch-01"),
        port(5, "Unidentified"),
        port(14),
    ]
    cables = {"p1": "dvt1-con", "p3": "firewall-con", "p5": "emg-con", "p14": "cisco-con"}
    plan = plan_cables(observed, cables, [cisco, EMG])
    assert sorted(plan.drift, key=lambda d: d.port) == [
        Drift("p1", "SLC Port-01", "disconnected", "Disconnected"),
        Drift("p14", "SLC Port-14", "disconnected", "Disconnected"),
        Drift("p3", "SLC Port-03", "different_device", "edge-switch-01"),
    ]  # p5 is unidentified: nothing to compare


def test_reported_device_on_an_uncabled_port_is_drift():
    plan = plan_cables([port(3, "Managed", True, "FOC1234X0AB", "")], {}, [CISCO])
    assert plan.drift == [Drift("p3", "SLC Port-03", "not_recorded", "edge-switch-01")]


def test_no_drift_when_the_recorded_cable_matches():
    cisco = Target(
        "cisco", "edge-switch-01", "FOC1234X0AB", (ConsolePortRef("cisco-con", "Console", "p3"),)
    )
    plan = plan_cables(
        [port(3, "Managed", True, "FOC1234X0AB", "edge-switch-01")], {"p3": "cisco-con"}, [cisco]
    )
    assert plan.drift == []


def test_no_drift_for_another_console_port_on_the_reported_device():
    two = Target(
        "rtr",
        "rtr-01",
        "SN1",
        (ConsolePortRef("rtr-con", "Console"), ConsolePortRef("rtr-aux", "Aux", "p3")),
    )
    plan = plan_cables([port(3, "Managed", True, "SN1", "")], {"p3": "rtr-aux"}, [two])
    assert plan.drift == []


def test_no_drift_when_the_report_cant_be_compared():
    for observed in (
        port(5, "Identifying"),
        port(5, "Managed", True, "", ""),
        port(5, "Managed", True, "UNKNOWN-SN", "nobody"),
    ):
        plan = plan_cables([observed], {"p5": "emg-con"}, [EMG])
        assert plan.drift == [], observed


def test_drift_is_reported_when_a_finding_blocks_the_fix():
    """A hostname-only match may not replace a cable; the difference is still drift."""
    plan = plan_cables(
        [port(3, "Managed", True, "", "edge-switch-01")], {"p3": "firewall-con"}, [CISCO]
    )
    assert [f.kind for f in plan.findings] == ["hostname_only_match"]
    assert plan.drift == [Drift("p3", "SLC Port-03", "different_device", "edge-switch-01")]


def test_patch_panel_cable_is_never_drift():
    plan = plan_cables([port(3)], {"p3": OTHER}, [])
    assert plan.drift == []


NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def dark(minutes=None):
    """Port 3, Disconnected; ``minutes`` since an earlier run first saw it so."""
    since = NOW - timedelta(minutes=minutes) if minutes is not None else None
    return ObservedPort(
        "slc", "p3", "Disconnected", False, label="SLC Port-03", no_signal_since=since
    )


def wait(port_, remove_after, cables=None):
    cables = {"p3": "cisco-con"} if cables is None else cables
    return plan_cables([port_], cables, [], remove_after=parse_remove_after(remove_after), now=NOW)


def test_remove_after_values():
    for text, expected in {
        "0": timedelta(0),
        0: timedelta(0),
        "15m": timedelta(minutes=15),
        "4h": timedelta(hours=4),
        "2d": timedelta(days=2),
        "1d 6h": timedelta(days=1, hours=6),
        " 1D6H30M ": timedelta(days=1, hours=6, minutes=30),
        "0m": timedelta(0),
        "never": None,
        "Never": None,
    }.items():
        assert parse_remove_after(text) == expected, text


def test_remove_after_refuses_anything_it_would_have_to_guess():
    for text in ("", " ", "15", "-1h", "1.5h", "6h 1d", "1h 1h", "soon", "2w", "1d,6h", None, True):
        with pytest.raises(ValueError):
            parse_remove_after(text)


def test_zero_removes_the_cable_in_the_run_that_sees_no_signal():
    plan = wait(dark(), "0")
    assert plan.deletes == [Delete("p3", "disconnected", "SLC Port-03")]
    assert not plan.no_signal and not plan.findings


def test_a_wait_starts_in_the_run_that_first_sees_no_signal():
    plan = wait(dark(), "4h")
    assert plan.is_empty() and plan.unchanged == 1
    assert plan.no_signal == {"p3": NOW}
    (finding,) = plan.findings
    assert finding.kind == "cabled_no_signal"
    assert "after 2026-12-30 16:00 UTC" in finding.detail


def test_a_wait_ends_when_the_time_is_up():
    before = wait(dark(239), "4h")
    assert before.is_empty() and before.no_signal == {"p3": NOW - timedelta(minutes=239)}
    after = wait(dark(240), "4h")
    since = NOW - timedelta(minutes=240)
    assert after.deletes == [Delete("p3", "disconnected", "SLC Port-03", since)]
    assert not after.no_signal and not after.findings


def test_never_keeps_the_cable():
    plan = wait(dark(10**6), "never")
    assert plan.is_empty() and list(plan.no_signal) == ["p3"]
    assert "delete it if it was pulled" in plan.findings[0].detail


def test_signal_coming_back_ends_the_wait():
    """Powered on again: any state but Disconnected forgets the time, named device or not."""
    for state, attached in (("Identifying", False), ("Managed", True)):
        o = ObservedPort("slc", "p3", state, attached, no_signal_since=NOW - timedelta(days=9))
        plan = wait(o, "2d")
        assert plan.is_empty() and not plan.no_signal, state


def test_no_wait_for_a_port_without_a_cable_or_with_other_cabling():
    assert not wait(dark(), "2d", {}).no_signal
    panel = wait(dark(10**5), "2d", {"p3": OTHER})
    assert panel.is_empty() and not panel.no_signal


def test_a_move_and_a_replacement_do_not_wait():
    cisco = Target("cisco", "edge", "S1", (ConsolePortRef("cc", "Console", "p14"),))
    observed = [port(14), port(3, "Managed", True, "S1")]
    for text in ("2d", "never"):
        plan = plan_cables(
            observed,
            {"p14": "cc", "p3": "firewall-con"},
            [cisco],
            remove_after=parse_remove_after(text),
            now=NOW,
        )
        assert {(d.port, d.reason) for d in plan.deletes} == {("p14", "moved"), ("p3", "replaced")}
        assert [c.port for c in plan.creates] == ["p3"]
        assert not plan.no_signal and not plan.findings


def test_hostname_only_match_moves_its_own_cable_to_a_free_port():
    """A device with no serial on record still moves, as long as nothing contradicts the name."""
    ref = (ConsolePortRef("cc", "Console", "p14"),)
    observed = [port(14), port(3, "Managed", True, "S1", "edge-switch-01")]
    never = {"remove_after": None, "now": NOW}
    named = Target("cisco", "edge-switch-01", "", ref)
    plan = plan_cables(observed, {"p14": "cc"}, [named], **never)
    assert plan.deletes == [Delete("p14", "moved", "SLC Port-03")]
    assert [(c.port, c.matched_on) for c in plan.creates] == [("p3", "hostname")]

    other = Target("cisco", "edge-switch-01", "S2", ref)  # same name, different serial
    plan = plan_cables(observed, {"p14": "cc"}, [other], **never)
    assert plan.is_empty()
    assert [f.kind for f in plan.findings] == ["hostname_only_match", "cabled_no_signal"]
