"""Direct SLC checks, run by the change watch after its Percepxion port search.

Each SLC with an enabled check is read at most once per check interval: one login, one port
read, one logout (``percepxion.slccheck``). Its ports are compared with the port search the
watch just made, and a difference seen on two checks in a row opens a Percepxion drift record.

The SLC login comes from the plugin settings (``slc_login``), read from the environment like
the Percepxion password, and is never stored in the database.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from django.db import transaction
from netbox.plugins import get_plugin_config

from .percepxion import slccheck
from .percepxion.chat import drift_event, short_duration
from .sanitize import clean_text

DEFAULT_INTERVAL = 15  # minutes
MIN_INTERVAL = 5
MAX_INTERVAL = 24 * 60


class SlcLoginConfigError(ValueError):
    pass


def login_settings(raw=None) -> dict:
    """The ``slc_login`` setting, checked. {} when the direct check has no login.

    {"username": str, "password": str, "password_changed": "YYYY-MM-DD" (optional),
     "interval_minutes": int (optional, default 15),
     "networks": ["10.20.0.0/16", ...] (required: the only networks a check connects to)}"""
    raw = get_plugin_config("netbox_lantronix", "slc_login") if raw is None else raw
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise SlcLoginConfigError("slc_login must be a dictionary")
    unknown = set(raw) - {
        "username",
        "password",
        "password_changed",
        "interval_minutes",
        "networks",
    }
    if unknown:
        raise SlcLoginConfigError(f"slc_login has unknown keys: {sorted(unknown)}")
    username, password = raw.get("username"), raw.get("password")
    if not isinstance(username, str) or not username.strip():
        raise SlcLoginConfigError("slc_login needs a username")
    if not isinstance(password, str) or not password:
        raise SlcLoginConfigError("slc_login needs a password")
    changed = raw.get("password_changed")
    changed_at = None
    if changed:
        try:
            day = date.fromisoformat(str(changed))
        except ValueError:
            raise SlcLoginConfigError("slc_login password_changed must be YYYY-MM-DD") from None
        changed_at = datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
    interval = raw.get("interval_minutes", DEFAULT_INTERVAL)
    if not isinstance(interval, int) or not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise SlcLoginConfigError(
            f"slc_login interval_minutes must be {MIN_INTERVAL} to {MAX_INTERVAL}"
        )
    try:
        networks = slccheck.parse_networks(raw.get("networks"))
    except ValueError as exc:
        raise SlcLoginConfigError(f"slc_login networks {exc}") from None
    if not networks:
        raise SlcLoginConfigError(
            "slc_login needs networks: the SLC management networks a check may connect to"
        )
    return {
        "username": username.strip(),
        "password": password,
        "changed": changed_at,
        "interval": interval,
        "networks": networks,
    }


def address(link) -> str:
    """The SLC's address: the device's primary IP, else the one Percepxion reports."""
    device = link.device
    if device.primary_ip:
        return str(device.primary_ip.address.ip)
    return link.mgmt_ip or ""


def run(source, states, devices, now, logger, reader=None, offered=None) -> list:
    """Check the source's due SLCs. Returns chat events for drift opened or resolved.

    ``states``: {Percepxion device ID: {port number: PxPortState}} from the watch's port
    search. ``devices``: the watch's PxDevice list. ``reader`` and ``offered`` replace the
    network calls in tests."""
    from .models import LinkStatusChoices, PercepxionDrift, SlcCheck

    reader = reader or slccheck.read_ports
    offered = offered or slccheck.offered_fingerprint
    # Checks turned off, or for links no longer active, leave no drift open behind them.
    PercepxionDrift.objects.filter(link__source=source, closed__isnull=True).exclude(
        link__slc_check__enabled=True, link__status=LinkStatusChoices.ACTIVE
    ).update(closed=now)
    checks = list(
        SlcCheck.objects.filter(
            link__source=source, link__status=LinkStatusChoices.ACTIVE, enabled=True
        ).select_related(
            "link", "link__device", "link__device__primary_ip4", "link__device__primary_ip6"
        )
    )
    if not checks:
        return []
    try:
        login = login_settings()
    except SlcLoginConfigError:
        login = {}  # checked at startup; changed at run time: report it per check below
    interval = timedelta(minutes=login.get("interval", DEFAULT_INTERVAL))
    due = [c for c in checks if c.checked is None or now - c.checked >= interval]
    status_of = {d.device_id: d.status for d in devices}
    jobs = {}
    for c in due:
        pxid = c.link.percepxion_device_id
        if status_of.get(pxid) != "Connected" or not states.get(pxid):
            c.record(
                status="percepxion_offline",
                message="Percepxion doesn't show this SLC connected with current ports; "
                "nothing to compare, so the SLC wasn't read",
                checked=now,
            )
            continue
        if not login:
            c.record(status="no_login", message="Set slc_login in the plugin settings", checked=now)
            continue
        host = address(c.link)
        if c.cert_sha256 and c.pinned_address == host:
            jobs[("read", c.pk)] = slccheck.job(
                reader,
                host,
                c.cert_sha256,
                login["username"],
                login["password"],
                networks=login["networks"],
            )
        else:
            # No pin, or a pin set for another address: whoever changed the address may now
            # hold it. Read only the certificate offered there; no login is sent.
            jobs[("offer", c.pk)] = slccheck.job(offered, host, networks=login["networks"])
    results = slccheck.read_many(jobs)
    # A certificate that no longer matches: read what the SLC offers now, for the admin.
    mismatched = {}
    for c in due:
        r = results.get(("read", c.pk))
        if isinstance(r, slccheck.SlcError) and r.status == "pin_mismatch":
            mismatched[("offer", c.pk)] = slccheck.job(
                offered, address(c.link), networks=login["networks"]
            )
    results.update(slccheck.read_many(mismatched))

    events = []
    for c in due:
        read, offer = results.get(("read", c.pk)), results.get(("offer", c.pk))
        name = c.link.device.name or ""
        offered_pin = offer if isinstance(offer, str) else ""
        if read is None and offer is None:
            continue  # recorded above
        host = address(c.link)
        if read is None:  # no pin for this address: only the certificate was read
            if c.cert_sha256:
                status = "address_changed"
                was = c.pinned_address or "unknown"
                message = (
                    f"The SLC's address is {host or 'unknown'}, not {was} where its "
                    "certificate was pinned. No login sent; pin again for this address"
                )
            else:
                status = "awaiting_pin"
                message = (
                    slccheck.FACTORY_MESSAGE
                    if offered_pin in slccheck.FACTORY_PINS
                    else "Compare the offered certificate with the SLC's own, then pin it"
                )
            if isinstance(offer, slccheck.SlcError) and not c.cert_sha256:
                status, message = offer.status, str(offer)
            c.record(
                status=status,
                message=message,
                offered_sha256=offered_pin,
                offered_address=host if offered_pin else "",
                checked=now,
            )
            log = logger.warning if status == "address_changed" else logger.info
            log(f"SLC check {name}: {message}")
            continue
        if isinstance(read, slccheck.SlcError):
            c.record(
                status=read.status,
                message=str(read),
                offered_sha256=offered_pin,
                offered_address=host if offered_pin else "",
                checked=now,
            )
            logger.warning(f"SLC check {name}: {read}")
            continue
        comparison = slccheck.compare(
            states[c.link.percepxion_device_id], read.ports, now.timestamp()
        )
        confirmed, pending = slccheck.confirm(c.pending, comparison.mismatches)
        warnings = list(read.warnings)
        age = slccheck.password_warning(login["changed"], now.timestamp())
        if age:
            warnings.append(age)
        with transaction.atomic():
            opened, closed = _drift(c.link, comparison, confirmed, now, events, source.name)
        c.record(
            status="ok",
            message=f"Read {len(read.ports)} ports; {len(comparison.mismatches)} differ, "
            f"{len(comparison.unsettled)} changed too recently to compare",
            offered_sha256="",
            offered_address="",
            checked=now,
            last_success=now,
            warnings=warnings,
            pending=pending,
        )
        logger.info(
            f"SLC check {name}: signed in as {login['username']}, read {len(read.ports)} ports, "
            f"signed out ({read.seconds} s). Drift opened {opened}, closed {closed}"
        )
        for w in warnings:
            logger.warning(f"SLC check {name}: {w}")
    return events


def _drift(link, comparison, confirmed, now, events, source_name) -> tuple[int, int]:
    from .models import PercepxionDrift

    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    slc = link.device.name or ""
    current = {m.port: m for m in comparison.mismatches}
    records = {
        d.port_number: d for d in PercepxionDrift.objects.filter(link=link, closed__isnull=True)
    }
    opened = closed = 0

    def note(is_open, record, lasted=""):
        events.append(
            drift_event(
                is_open,
                "NetBox",
                slc,
                record.port_number,
                "percepxion_" + record.kind,
                record.percepxion,
                record.slc,
                lasted,
                stamp,
            )
        )

    for m in confirmed:
        record = records.get(m.port)
        values = {
            "kind": m.kind,
            "percepxion": clean_text(m.percepxion, 100),
            "slc": clean_text(m.slc, 100),
        }
        if record is None:
            record = PercepxionDrift.objects.create(
                link=link, port_number=m.port, opened=now, last_seen=now, **values
            )
            records[m.port] = record
            opened += 1
            note(True, record)
        else:
            for key, value in values.items():
                setattr(record, key, value)
            record.last_seen = now
            record.save()
    for port, record in records.items():
        if port in current:
            if record.last_seen != now:
                record.last_seen = now
                record.save(update_fields=["last_seen"])
        elif port in comparison.compared:
            record.closed = now
            record.save(update_fields=["closed"])
            closed += 1
            note(False, record, short_duration(now - record.opened))
    return opened, closed
