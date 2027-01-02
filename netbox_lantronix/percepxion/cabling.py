# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Decide console cable changes from what the SLC reports on each port. No ORM imports.

With cable management on, Percepxion is the system of record for console cables on a synced
SLC's ports: the SLC sees the line signals and the attached device, so its report wins over a
cable someone drew earlier. The rules are deliberately narrow:

- Disconnected means no line signals. A device that is powered off looks the same as a cable
  that was pulled, so how long to wait before the cable goes is the user's setting
  (``remove_after``): zero removes it in the run that sees no signal, None never does. While a
  cable is kept, a finding lists the port, and the caller stores when the signal was first
  missing (``CablePlan.no_signal``) and passes it back in the next run.
- The wait applies to Disconnected ports only. A cable goes at once when the SLC reports
  another device on the port (replaced), or the same device on another port (moved).
- A port that is Identifying, Unidentified or Authenticating has something plugged in that
  discovery hasn't named yet; its cable is left alone.
- Create a cable only when the SLC reports an attached device that matches exactly one
  device by serial, or failing that exactly one by hostname, and that device has one clear
  console port. The attached device reports its own hostname, so a hostname-only match never
  replaces another device's cable. It moves the device's own cable only from a Disconnected
  port to a free one, and only when the two serials don't contradict each other.
- Callers limit the candidate devices to the sync's own scope (the SLCs' sites or locations,
  and what the sync user may change), so a reported serial or hostname can't reach a device
  outside it.
- A device that turns up on a different port moves: its old cable is removed only when that
  old port is one this run manages and the SLC reports it Disconnected in the same run. The
  serial and hostname are what the attached device says about itself, a claim rather than
  proof, so one report can't pull a cable off a port that still has something plugged in.
  A console port cabled to something else (a patch panel, a port outside the sync) is never
  touched; that is a finding.
- Ports without a telemetry state this run (the view failed or skipped the device) are never
  changed, and neither is a cable that doesn't end on a console port (a patch panel).

Drift is the difference itself, listed whether or not cables are managed: a recorded cable on a
port the SLC reports Disconnected, a matched device reported on a port with no cable, or a
cable to a different device than the one reported. A port whose attached device is unnamed,
unmatched or ambiguous has no drift: the SLC's report can't be compared. With cable management
on, drift that the sync fixes is gone when the plan is computed again after the writes.

Keys are opaque and hashable (ORM primary keys in practice), so both integrations use the
same decision code with their own snapshots.
"""

from __future__ import annotations

import re
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

DISCONNECTED = "disconnected"
CONSOLE_NAMES = ("console", "con0", "con 0", "serial console")


@dataclass(frozen=True)
class ObservedPort:
    """One SLC port as the telemetry view reported it this run."""

    slc: Hashable  # SLC device key
    port: Hashable  # SLC console server port key
    state: str
    attached: bool
    serial: str = ""
    hostname: str = ""
    label: str = ""  # human-readable "SLC Port-03", for findings and journal text
    # When an earlier run first saw this port cabled with no signal, None if it didn't.
    no_signal_since: datetime | None = None


@dataclass(frozen=True)
class ConsolePortRef:
    key: Hashable
    name: str
    # The console server port at the other end of its cable, None if uncabled, OTHER if the
    # cable reaches anything that isn't a console server port.
    cabled_to: Hashable | None = None


OTHER = object()


@dataclass(frozen=True)
class Target:
    """A device that could be the one attached to an SLC port."""

    key: Hashable
    name: str
    serial: str
    console_ports: tuple[ConsolePortRef, ...] = ()


@dataclass(frozen=True)
class Delete:
    port: Hashable  # console server port whose cable goes
    reason: str  # "disconnected", "replaced" or "moved"
    label: str = ""
    since: datetime | None = None  # "disconnected" after a wait: when the signal went


@dataclass(frozen=True)
class Create:
    port: Hashable  # console server port
    target: Hashable  # device key
    console_port: Hashable
    label: str = ""
    target_name: str = ""
    matched_on: str = ""  # "serial" or "hostname"


@dataclass(frozen=True)
class CableFinding:
    kind: str
    label: str
    detail: str


@dataclass(frozen=True)
class Drift:
    """A port where the recorded cable and the SLC's report disagree."""

    port: Hashable
    label: str
    kind: str  # "disconnected", "not_recorded" or "different_device"
    reported: str  # "Disconnected", or the matched device's name


@dataclass
class CablePlan:
    deletes: list[Delete] = field(default_factory=list)
    creates: list[Create] = field(default_factory=list)
    findings: list[CableFinding] = field(default_factory=list)
    drift: list[Drift] = field(default_factory=list)
    unchanged: int = 0
    # Disconnected ports that keep their cable -> when the signal was first missing. The caller
    # stores these and forgets any other observed port's time.
    no_signal: dict[Hashable, datetime] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not (self.deletes or self.creates)


REMOVE_AFTER_HELP = "Use 0, never, or days, hours and minutes such as 2d, 4h, 15m or 1d 6h"
_WAIT = re.compile(r"(?:(\d{1,6})d)?\s*(?:(\d{1,6})h)?\s*(?:(\d{1,6})m)?", re.ASCII)


def parse_remove_after(value: object) -> timedelta | None:
    """How long a Disconnected port keeps its cable: zero for "0", None for "never".

    Raises ValueError for anything else that isn't days, hours and minutes in that order. A bare
    number other than 0 is refused, because its unit would be a guess."""
    text = str(value).strip().lower()
    if text == "never":
        return None
    if text == "0":
        return timedelta(0)
    match = _WAIT.fullmatch(text)
    if not match or not any(match.groups()):
        raise ValueError(REMOVE_AFTER_HELP)
    days, hours, minutes = (int(x or 0) for x in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes)


def _norm(value: str) -> str:
    return (value or "").strip().casefold()


def _unique(items: list) -> object | None:
    return items[0] if len(items) == 1 else None


def _utc(when: datetime, wait: timedelta = timedelta(0)) -> str:
    return (when.astimezone(UTC) + wait).strftime("%Y-%m-%d %H:%M UTC")


def _serials_differ(o: ObservedPort, target: Target) -> bool:
    reported, recorded = _norm(o.serial), _norm(target.serial)
    return bool(reported and recorded and reported != recorded)


def _console_port(target: Target) -> ConsolePortRef | None:
    ports = list(target.console_ports)
    if len(ports) == 1:
        return ports[0]
    named = [p for p in ports if _norm(p.name) in CONSOLE_NAMES]
    return _unique(named)


def plan_cables(
    observed: Iterable[ObservedPort],
    cables: dict[Hashable, Hashable | None],
    targets: Iterable[Target],
    remove_after: timedelta | None = timedelta(0),
    now: datetime | None = None,
) -> CablePlan:
    """Return the cable changes for one run.

    observed: every managed SLC port that has a telemetry state this run.
    cables: console server port key -> the console port key at the far end of its cable,
        OTHER when the cable reaches something else, None or absent when uncabled.
    targets: candidate attached devices, with their console ports and where those are cabled.
    remove_after: how long a Disconnected port keeps its cable (see ``parse_remove_after``).
    now: the run's time, timezone-aware.
    """
    now = now or datetime.now(UTC)
    observed = list(observed)
    managed = {o.port for o in observed}
    disconnected = {o.port for o in observed if not o.attached and _norm(o.state) == DISCONNECTED}
    result = CablePlan()
    by_serial: dict[str, list[Target]] = {}
    by_name: dict[str, list[Target]] = {}
    for t in targets:
        if _norm(t.serial):
            by_serial.setdefault(_norm(t.serial), []).append(t)
        if _norm(t.name):
            by_name.setdefault(_norm(t.name), []).append(t)

    deleting: set[Hashable] = set()
    claimed: dict[Hashable, str] = {}  # console port key -> observed label that claimed it

    def delete(port, reason, label, since=None):
        if port not in deleting:
            deleting.add(port)
            result.deletes.append(Delete(port, reason, label, since))

    # Ports that report a device go first, so a device that moved is settled before the
    # Disconnected port it left is visited.
    order = sorted(observed, key=lambda o: 0 if o.attached else 1)
    for o in order:
        current = cables.get(o.port)
        if current is OTHER:
            # Patch panels and other cabling infrastructure are never the SLC's to judge.
            if o.attached or _norm(o.state) == DISCONNECTED:
                result.findings.append(
                    CableFinding(
                        "port_cabled_elsewhere",
                        o.label,
                        "The SLC port's cable doesn't end on a console port; left as is",
                    )
                )
            result.unchanged += 1
            continue
        if not o.attached:
            if _norm(o.state) == DISCONNECTED and current is not None:
                result.drift.append(Drift(o.port, o.label, "disconnected", "Disconnected"))
            # A device that moved was settled above, so its old port is already in `deleting`.
            if o.port in deleting:
                continue
            if _norm(o.state) == DISCONNECTED and current is not None:
                since = o.no_signal_since or now
                if remove_after is not None and now - since >= remove_after:
                    delete(o.port, "disconnected", o.label, since if remove_after else None)
                    continue
                result.no_signal[o.port] = since
                then = (
                    "Cable kept; delete it if it was pulled"
                    if remove_after is None
                    else f"The cable is removed at the first sync after {_utc(since, remove_after)}"
                )
                result.findings.append(
                    CableFinding(
                        "cabled_no_signal",
                        o.label,
                        f"No line signals since {_utc(since)}: the device is powered off or the "
                        f"cable was pulled. {then}",
                    )
                )
            result.unchanged += 1
            continue
        target, matched_on = _match(o, by_serial, by_name, result)
        if target is None:
            result.unchanged += 1
            continue
        cp = _console_port(target)
        if cp is None:
            detail = (
                f"{target.name} has no console port"
                if not target.console_ports
                else f"{target.name} has several console ports and none is named Console"
            )
            result.findings.append(CableFinding("console_port_unclear", o.label, detail))
            result.unchanged += 1
            continue
        if cp.key in claimed:
            result.findings.append(
                CableFinding(
                    "duplicate_attachment",
                    o.label,
                    f"{target.name} is also reported on {claimed[cp.key]}; no cable changed",
                )
            )
            continue
        claimed[cp.key] = o.label
        if current == cp.key:
            result.unchanged += 1
            continue
        if current is None:
            result.drift.append(Drift(o.port, o.label, "not_recorded", target.name))
        elif current not in {ref.key for ref in target.console_ports}:
            # Cabled to another console port of the same device is a port choice, not drift.
            result.drift.append(Drift(o.port, o.label, "different_device", target.name))
        if cp.cabled_to is OTHER or (cp.cabled_to is not None and cp.cabled_to not in managed):
            result.findings.append(
                CableFinding(
                    "console_port_cabled_elsewhere",
                    o.label,
                    f"{target.name} {cp.name} is cabled to something outside this sync; "
                    "remove that cable to let the SLC's report win",
                )
            )
            result.unchanged += 1
            continue
        if cp.cabled_to is not None and cp.cabled_to != o.port and cp.cabled_to not in disconnected:
            result.findings.append(
                CableFinding(
                    "still_reported_elsewhere",
                    o.label,
                    f"{target.name} {cp.name} is cabled to another SLC port that isn't "
                    "Disconnected; no cable changed until that port reports Disconnected",
                )
            )
            result.unchanged += 1
            continue
        if matched_on == "hostname" and (
            current is not None or (cp.cabled_to is not None and _serials_differ(o, target))
        ):
            # A device can report any hostname it likes, so it never pushes another device's
            # cable off a port, and a serial that says otherwise outranks the name.
            result.findings.append(
                CableFinding(
                    "hostname_only_match",
                    o.label,
                    f"{target.name} matched on hostname only, and a cable would have to be "
                    "removed; correct its serial number in the source of truth to let the sync "
                    "do it",
                )
            )
            result.unchanged += 1
            continue
        if current is not None:
            delete(o.port, "replaced", o.label)
        if cp.cabled_to is not None and cp.cabled_to != o.port:
            delete(cp.cabled_to, "moved", o.label)
        result.creates.append(Create(o.port, target.key, cp.key, o.label, target.name, matched_on))
    return result


def _match(o: ObservedPort, by_serial, by_name, result: CablePlan):
    """(Target, "serial" | "hostname"), or (None, "") with a finding when it's ambiguous."""
    serial, host = _norm(o.serial), _norm(o.hostname)
    if not serial and not host:
        return None, ""  # attached, but discovery hasn't named it yet
    if serial:
        same = by_serial.get(serial, [])
        if len(same) == 1:
            return same[0], "serial"
        if len(same) > 1:
            result.findings.append(
                CableFinding("attached_ambiguous", o.label, "Several devices have this serial")
            )
            return None, ""
    if host:
        same = by_name.get(host, [])
        if len(same) == 1:
            return same[0], "hostname"
        if len(same) > 1:
            result.findings.append(
                CableFinding("attached_ambiguous", o.label, "Several devices have this name")
            )
            return None, ""
    result.findings.append(
        CableFinding(
            "attached_unmatched",
            o.label,
            "No device matches the attached device's serial or hostname",
        )
    )
    return None, ""
