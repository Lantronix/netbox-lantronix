# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Prometheus metrics from what the change watch last read. No ORM, no HTTP, no Percepxion call.

The change watch stores a snapshot (``snapshot``) after each successful read; a scrape turns
the stored snapshots and the open cable drift into metric families (``families``) and, in
NetBox, into the Prometheus text format (``render``). Nautobot hands the families to its own
metrics endpoint.

Names and labels follow the exporter-metrics v1 contract, so dashboards and alert rules built on
it work. The watch reads device search and port search only, so the contract's telemetry-only
metrics (port sessions, managed-device uptime, CPU, memory and onboarded time) aren't served.
``lantronix_cable_drift`` is added, and for SLCs with the direct check on,
``lantronix_percepxion_drift``, ``lantronix_slc_check_up`` and
``lantronix_slc_check_last_success_timestamp_seconds``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..sanitize import clean_text
from .records import PxDevice, PxPort

SNAPSHOT_VERSION = 1
LABEL_MAX = 64
ERROR_STAGES = ("device_search", "login", "port_search")
PORT_STATES = (
    "Connected",
    "Unknown",
    "Identifying",
    "Partially Identified",
    "Identified",
    "Unidentified",
    "Authenticating",
    "Managed",
    "Quarantine",
    "Error",
    "Disconnected",
)


def _label(value) -> str:
    return clean_text(value, LABEL_MAX)


def _attached(state: str) -> bool:
    return state.strip().lower() not in ("", "disconnected")


def snapshot(
    devices: Iterable[PxDevice],
    ports: Iterable[PxPort],
    device_ids,
    org_id: str,
    now: float,
    cycle_seconds: float | None = None,
    previous: dict | None = None,
) -> dict:
    """What one successful watch read, as JSON-safe data for the cache.

    Only the given console servers in the given organization are kept. Error counts carry
    over from ``previous``."""
    wanted = set(device_ids)
    devs = {}
    for d in devices:
        if d.device_id in wanted and org_id in d.org_ids:
            devs[d.device_id] = {
                "name": _label(d.name) or d.device_id,
                "dev_type": _label(d.dev_type),
                "model": _label(d.model),
                "product_family": _label(d.product_family),
                "serial": _label(d.serial),
                "status": _label(d.status) or "Unknown",
                "firmware": _label(d.firmware) or "unknown",
                "last_contact": d.last_contact,
                "temperature": d.temperature,
                "power_supplies": {name: ok for name, ok in d.power_supplies},
            }
    by_device: dict[str, dict[str, dict]] = {}
    for p in ports:
        if p.device_id not in devs or org_id not in p.org_ids or p.number <= 0:
            continue
        attached = _attached(p.state)
        entry = {"state": _label(p.state) or "Unknown", "attached": attached}
        if attached:
            f = p.facts
            entry.update(
                hostname=_label(p.hostname),
                make=_label(f.get("make", "")),
                os=_label(f.get("os", "")),
                os_version=_label(f.get("os_version", "")),
                model=_label(f.get("model", "")),
            )
        by_device.setdefault(p.device_id, {})[str(p.number)] = entry
    return {
        "version": SNAPSHOT_VERSION,
        "last_success": now,
        "cycle_seconds": cycle_seconds,
        "errors": dict((previous or {}).get("errors") or {}),
        "devices": devs,
        "ports": by_device,
    }


def with_error(previous: dict | None, stage: str) -> dict:
    """The previous snapshot, kept as it was, with one more error counted for ``stage``."""
    snap = dict(previous or {"version": SNAPSHOT_VERSION, "devices": {}, "ports": {}})
    errors = dict(snap.get("errors") or {})
    errors[stage] = errors.get(stage, 0) + 1
    snap["errors"] = errors
    return snap


@dataclass
class Family:
    name: str
    kind: str  # "gauge" or "counter"
    help: str
    labels: tuple[str, ...] = ()
    samples: list[tuple[tuple[str, ...], float]] = field(default_factory=list)

    def add(self, values: Iterable[str], value: float) -> None:
        self.samples.append((tuple(values), float(value)))


@dataclass(frozen=True)
class Drift:
    """One open cable drift record, for ``lantronix_cable_drift``."""

    device_id: str
    device: str
    port: str
    kind: str


@dataclass(frozen=True)
class SlcCheck:
    """One SLC with the direct check on, for ``lantronix_slc_check_*``."""

    device_id: str
    device: str
    status: str  # slccheck.STATUSES
    last_success: float | None = None


def families(
    sources: Iterable[tuple[dict | None, float]],
    drift: Iterable[Drift] = (),
    now: float = 0.0,
    version: str = "",
    firmware_targets: dict[str, str] | None = None,
    percepxion_drift: Iterable[Drift] = (),
    slc_checks: Iterable[SlcCheck] = (),
) -> list[Family]:
    """Metric families from each source's stored snapshot and how old it may get.

    ``sources``: (snapshot or None, stale_after seconds) per source. The exporter is up only
    when every source has a snapshot younger than its ``stale_after``. The oldest last success
    is reported, so a stale source shows even when another is fresh. A device read by two
    sources is reported once."""
    targets = firmware_targets or {}
    sources = list(sources)
    snaps = [s for s, _ in sources if s]
    fresh = bool(sources) and all(
        s and s.get("last_success") is not None and now - s["last_success"] <= stale
        for s, stale in sources
    )
    out: list[Family] = []

    info = Family("percepxion_exporter_build_info", "gauge", "Plugin version", ("version",))
    info.add([version], 1)
    up = Family(
        "percepxion_exporter_up",
        "gauge",
        "1 if every source's change watch read Percepxion recently",
    )
    up.add([], 1 if fresh else 0)
    out += [info, up]
    successes = [s.get("last_success") for s in snaps]
    if snaps and None not in successes:
        last = Family(
            "percepxion_exporter_last_success_timestamp_seconds",
            "gauge",
            "Last successful change watch read (the oldest across sources)",
        )
        last.add([], min(successes))
        out.append(last)
    cycles = [s.get("cycle_seconds") for s in snaps if s.get("cycle_seconds") is not None]
    if cycles:
        cycle = Family(
            "percepxion_exporter_cycle_duration_seconds",
            "gauge",
            "Wall time of the slowest last change watch read",
        )
        cycle.add([], max(cycles))
        out.append(cycle)
    errors = Family("percepxion_exporter_errors", "counter", "Collection errors", ("stage",))
    totals = dict.fromkeys(ERROR_STAGES, 0)
    for s in snaps:
        for stage, count in (s.get("errors") or {}).items():
            totals[stage] = totals.get(stage, 0) + int(count)
    for stage in sorted(totals):
        errors.add([stage], totals[stage])
    out.append(errors)

    devices: dict[str, dict] = {}
    ports: dict[str, dict] = {}
    for s in snaps:
        for device_id, d in (s.get("devices") or {}).items():
            devices.setdefault(device_id, d)
            ports.setdefault(device_id, (s.get("ports") or {}).get(device_id) or {})

    d_labels = ("device_id", "device")
    dev_info = Family(
        "percepxion_device_info",
        "gauge",
        "Device identity",
        ("device_id", "device", "model", "product_family", "dev_type", "serial"),
    )
    dev_up = Family(
        "percepxion_device_up", "gauge", "1 if Percepxion reports the device Connected", d_labels
    )
    status = Family(
        "percepxion_device_status", "gauge", "Current Percepxion status", (*d_labels, "status")
    )
    fw = Family(
        "percepxion_device_firmware_info",
        "gauge",
        "Running firmware",
        (*d_labels, "model", "version"),
    )
    fw_target = Family(
        "percepxion_device_firmware_on_target",
        "gauge",
        "1 if running firmware matches the configured target for the model",
        (*d_labels, "model", "version", "target"),
    )
    contact = Family(
        "percepxion_device_last_contact_timestamp_seconds",
        "gauge",
        "Last contact with Percepxion",
        d_labels,
    )
    temp = Family(
        "percepxion_device_temperature_celsius", "gauge", "Internal temperature", d_labels
    )
    psu = Family(
        "percepxion_device_power_supply_ok",
        "gauge",
        "1 if the supply reports Ok",
        (*d_labels, "supply"),
    )
    for device_id in sorted(devices):
        d = devices[device_id]
        key = (device_id, d["name"])
        dev_info.add(
            (device_id, d["name"], d["model"], d["product_family"], d["dev_type"], d["serial"]), 1
        )
        dev_up.add(key, 1 if d["status"] == "Connected" else 0)
        status.add((*key, d["status"]), 1)
        fw.add((*key, d["model"], d["firmware"]), 1)
        target = targets.get(d["model"]) or targets.get(d["product_family"])
        if target:
            fw_target.add(
                (*key, d["model"], d["firmware"], target), 1 if d["firmware"] == target else 0
            )
        if d.get("last_contact") is not None:
            contact.add(key, d["last_contact"])
        if d.get("temperature") is not None:
            temp.add(key, d["temperature"])
        for supply, ok in sorted((d.get("power_supplies") or {}).items()):
            psu.add((*key, supply), 1 if ok else 0)
    out += [dev_info, dev_up, status, fw, fw_target, contact, temp, psu]

    p_labels = (*d_labels, "port")
    state = Family(
        "percepxion_port_state", "gauge", "Port discovery state (StateSet)", (*p_labels, "state")
    )
    attached = Family(
        "percepxion_port_attached", "gauge", "1 if a managed device is attached", p_labels
    )
    md_info = Family(
        "percepxion_managed_device_info",
        "gauge",
        "Attached managed device",
        (*p_labels, "hostname", "make", "os", "os_version", "model"),
    )
    for device_id in sorted(ports):
        name = devices[device_id]["name"]
        for number in sorted(ports[device_id], key=int):
            p = ports[device_id][number]
            key = (device_id, name, number)
            states = PORT_STATES if p["state"] in PORT_STATES else (*PORT_STATES, p["state"])
            for s in states:
                state.add((*key, s), 1 if s == p["state"] else 0)
            attached.add(key, 1 if p["attached"] else 0)
            if p["attached"]:
                md_info.add(
                    (*key, p["hostname"], p["make"], p["os"], p["os_version"], p["model"]), 1
                )
    out += [state, attached, md_info]

    cable = Family(
        "lantronix_cable_drift",
        "gauge",
        "1 while the recorded console cable and the console server's report disagree",
        (*p_labels, "kind"),
    )
    for d in sorted(drift, key=lambda x: (x.device, x.port, x.kind)):
        cable.add((_label(d.device_id), _label(d.device), _label(d.port), d.kind), 1)
    out.append(cable)

    px_drift = Family(
        "lantronix_percepxion_drift",
        "gauge",
        "1 while Percepxion's port state and the SLC's own report disagree",
        (*p_labels, "kind"),
    )
    for d in sorted(percepxion_drift, key=lambda x: (x.device, x.port, x.kind)):
        px_drift.add((_label(d.device_id), _label(d.device), _label(d.port), d.kind), 1)
    c_labels = ("device_id", "device")
    check_up = Family(
        "lantronix_slc_check_up",
        "gauge",
        "1 when the last direct check read the SLC and compared its ports",
        c_labels,
    )
    check_ok = Family(
        "lantronix_slc_check_last_success_timestamp_seconds",
        "gauge",
        "Unix time of the last direct check that read the SLC",
        c_labels,
    )
    for c in sorted(slc_checks, key=lambda x: (x.device, x.device_id)):
        key = (_label(c.device_id), _label(c.device))
        check_up.add(key, 1 if c.status == "ok" else 0)
        if c.last_success is not None:
            check_ok.add(key, c.last_success)
    out += [px_drift, check_up, check_ok]
    return out


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value))


def render(fams: Iterable[Family]) -> str:
    """Prometheus text exposition format 0.0.4."""
    lines = []
    for f in fams:
        name = f"{f.name}_total" if f.kind == "counter" else f.name
        lines.append(f"# HELP {name} {f.help.replace(chr(92), chr(92) * 2)}")
        lines.append(f"# TYPE {name} {f.kind}")
        for values, value in f.samples:
            if f.labels:
                pairs = ",".join(
                    f'{k}="{_escape(v)}"' for k, v in zip(f.labels, values, strict=True)
                )
                lines.append(f"{name}{{{pairs}}} {_number(value)}")
            else:
                lines.append(f"{name} {_number(value)}")
    return "\n".join(lines) + "\n"


CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
