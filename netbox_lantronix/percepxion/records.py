# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Plain records read from Percepxion. No NetBox, Nautobot or Django imports.

String fields are kept raw; sanitizing happens in the sync planner.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


def _to_int(value: Any) -> int:
    """Percepxion returns counts as strings ("16"); missing or junk becomes 0."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _org_ids(tenants: Any) -> frozenset[str]:
    if not isinstance(tenants, list):
        return frozenset()
    return frozenset(
        str(t["id"]) for t in tenants if isinstance(t, dict) and t.get("id") not in (None, "")
    )


def _str_or_none(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def _to_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_timestamp(value: Any) -> float | None:
    """ISO-8601 (Z, offset or a nanosecond fraction) to Unix seconds, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)  # Python keeps 6 fraction digits; Percepxion 9
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def steady_state(state: str) -> str:
    """A port's discovery state with ``Identifying`` read as ``Unidentified``.

    The SLC retries a port it can't identify, so the port alternates between the two for as
    long as it stays cabled. Both mean the same thing here: something is plugged in and isn't
    named. Stored and compared as one state, a retry is no change."""
    return "Unidentified" if state.strip().lower() == "identifying" else state


def _supplies(attrs: dict) -> tuple[tuple[str, bool], ...]:
    out = []
    for key, name in (("power_supply_a", "a"), ("power_supply_b", "b")):
        value = attrs.get(key)
        if isinstance(value, str) and value.strip():
            out.append((name, value.strip().lower() == "ok"))
    return tuple(out)


@dataclass(frozen=True)
class PxDevice:
    device_id: str
    name: str
    serial: str
    model: str
    rj45_ports: int
    usb_ports: int
    org_ids: frozenset[str]
    ip: str | None
    product_family: str
    firmware: str = ""
    # Health, for metrics: Percepxion's status ("Connected", ...), device type ("ltrx_itm" for
    # console servers), last contact as Unix seconds, internal temperature, supply A/B Ok.
    status: str = ""
    dev_type: str = ""
    last_contact: float | None = None
    temperature: float | None = None
    power_supplies: tuple[tuple[str, bool], ...] = ()

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> PxDevice:
        attrs = raw.get("attributes") or {}
        if not isinstance(attrs, dict):
            attrs = {}
        return cls(
            device_id=str(raw.get("device_id", "")),
            name=str(raw.get("device_name") or ""),
            serial=str(raw.get("serial_num") or ""),
            model=str(attrs.get("model") or ""),
            rj45_ports=_to_int(attrs.get("num_rj45_ports")),
            usb_ports=_to_int(attrs.get("num_usb_ports")),
            org_ids=_org_ids(raw.get("tenant")),
            ip=_str_or_none(attrs.get("ipaddress")),
            product_family=str(attrs.get("product_family") or ""),
            firmware=str(attrs.get("firmware_ver") or ""),
            status=str(raw.get("status") or ""),
            dev_type=str(raw.get("dev_type") or ""),
            last_contact=_to_timestamp(raw.get("last_contacted")),
            temperature=_to_float(attrs.get("internal_temp")),
            power_supplies=_supplies(attrs),
        )


@dataclass(frozen=True)
class PxPort:
    device_id: str
    number: int
    name: str
    hostname: str
    facts: dict[str, str] = field(default_factory=dict)
    org_ids: frozenset[str] = frozenset()
    # Discovery state from port search (connection.status): Disconnected, Identifying,
    # Managed, ... Port search keeps the last device's identity after it leaves, so the state
    # decides whether anything is attached, never the hostname or model.
    state: str = ""

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> PxPort:
        hw = raw.get("hardware") or {}
        net = raw.get("network") or {}
        conn = raw.get("connection") or {}
        return cls(
            device_id=str(raw.get("parent_device_id", "")),
            number=_to_int(raw.get("port_number")),
            name=str(raw.get("name") or ""),
            hostname=str(net.get("hostname") or ""),
            facts={
                "make": str(hw.get("make") or ""),
                "model": str(hw.get("model") or ""),
                "serial": str(hw.get("serial_number") or ""),
                "os": str(hw.get("os") or ""),
                "os_version": str(hw.get("os_version") or ""),
            },
            org_ids=_org_ids(raw.get("tenant")),
            state=str(conn.get("status") or "") if isinstance(conn, dict) else "",
        )
