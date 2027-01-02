# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Change watch: which console servers' ports changed since the last look.

One port search reads every console server's ports (``from_port_search``). Each port's state
becomes a short fingerprint of the fields a sync writes. A console server whose fingerprints
differ from the previous run's needs a focused sync. A server with no previous fingerprints is
a baseline, not a change, so a restart doesn't sync the whole fleet.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable

from .records import PxPort, steady_state
from .telemetry import PxPortState

FIELDS = ("state", "attached", "make", "os", "os_version", "model", "serial", "hostname")


def fingerprint(states: dict[int, PxPortState]) -> dict[str, str]:
    """Port number (as a string, so it survives a JSON cache) -> 16-hex-digit fingerprint."""
    out = {}
    for number, s in states.items():
        text = "\x1f".join(str(getattr(s, f)) for f in FIELDS)
        out[str(number)] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return out


def from_port_search(
    ports: Iterable[PxPort], device_ids: Collection[str], org_id: str
) -> dict[str, dict[int, PxPortState]]:
    """Port states of the given console servers in one organization, from port search.

    For change detection only: a port that isn't Disconnected counts as attached with whatever
    identity port search holds, and a Disconnected port as empty whatever identity it kept. A
    focused sync then reads the changed servers' full state from telemetry.
    """
    out: dict[str, dict[int, PxPortState]] = {}
    for p in ports:
        if p.device_id not in device_ids or org_id not in p.org_ids or p.number <= 0:
            continue
        if p.state.strip().lower() in ("", "disconnected"):
            state = PxPortState(p.number, p.state, False)
        else:
            f = p.facts
            state = PxPortState(
                number=p.number,
                state=steady_state(p.state),
                attached=True,
                make=f.get("make", ""),
                os=f.get("os", ""),
                os_version=f.get("os_version", ""),
                model=f.get("model", ""),
                serial=f.get("serial", ""),
                hostname=p.hostname,
            )
        out.setdefault(p.device_id, {})[p.number] = state
    return out


def changed(previous: dict[str, dict[str, str]], current: dict[str, dict[str, str]]) -> set[str]:
    """Device IDs whose port fingerprints differ, including ports that appeared or went away.

    Devices only in ``current`` are new baselines; devices only in ``previous`` (no longer
    read) are ignored."""
    return {
        device_id
        for device_id, ports in current.items()
        if device_id in previous and previous[device_id] != ports
    }
