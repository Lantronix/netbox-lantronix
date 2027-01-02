# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Check Percepxion's port state against the SLC's own report. No ORM imports.

An SLC can miss sending port changes to Percepxion while its Percepxion client reconnects, so
Percepxion can show a port state the SLC no longer has. Where the plugin can reach an SLC, it
reads ``GET /api/v2/ports`` from the SLC itself and compares.

Safety rules, in the order a reviewer checks them:

- The SLC's certificate is pinned by SHA-256, for the address it was pinned at: a changed
  address stops the check until an administrator pins again (``address_changed``). The pin is
  compared during the TLS handshake, so no login is sent to an SLC whose certificate doesn't
  match. There's no way to skip the check.
  ``offered_fingerprint`` reads the certificate an SLC offers now, without logging in, so an
  administrator can compare it and pin it.
- A pin for the certificate SLCs ship with is refused before anything is sent (``check_pin``):
  other units answer with it too.
- One session per check: log in, read ports once, log out, even when the read fails. Each answer
  is limited in size, and each connection in time, so an SLC can't hold up the others.
- Nothing is contacted outside the networks an administrator allows (``parse_networks``);
  with none allowed, nothing is contacted. Loopback, link-local, multicast, reserved and
  unspecified addresses are refused, IPv4 written as IPv6 included.
- ``login_warnings`` reads the rights the SLC reports for the login and warns when it can do
  more than read ports. The SLC has no read-only right; the least that can read ports is ``do``
  with data, listen and clear ports set to an unused port such as U1.
- A mismatch must be seen on two checks in a row, with the same values, before it is reported
  (``confirm``), and a port the SLC changed in the last two minutes isn't compared yet.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime

from ..sanitize import clean_text
from .records import steady_state

SETTLE_SECONDS = 120  # a port the SLC changed this recently isn't compared yet
CLOCK_AHEAD_SECONDS = 300  # SLC timestamps this far in the future are ignored, not trusted
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30  # 16 ports took 3 to 4 seconds on 9.8.0.0
CONNECTION_SECONDS = 60  # READ_TIMEOUT starts again with every byte; this doesn't
MAX_BODY = 2 * 1024 * 1024
MAX_PORT = 999
WORKERS = 4
PASSWORD_MAX_DAYS = 90
VALUE_MAX = 64
API = "/api/v2"

# Why a check didn't compare. "ok" means it read and compared.
STATUSES = (
    "ok",
    "unreachable",
    "pin_mismatch",
    "awaiting_pin",
    "address_changed",
    "login_failed",
    "read_refused",
    "bad_response",
    "no_address",
    "no_login",
    "percepxion_offline",
)
DRIFT_KINDS = ("state", "device")
# The certificate an SLC 9000 ships with. Other units have it too, so a pin on it doesn't say
# which one answered: no login is sent for such a pin.
FACTORY_PINS = frozenset({"ad3acd6b6d43b19f3f2926a8c858eafe6d79aa43287af1f211b2a6c09f5e3299"})
FACTORY_MESSAGE = (
    "This is the certificate SLCs ship with, which doesn't identify one SLC. "
    "Give the SLC its own certificate, then pin that"
)
_TOKEN = re.compile(r"^[\x21-\x7e]{1,4096}$")
_PIN = re.compile(r"^[0-9a-f]{64}$")
_EMPTY = ("", "null", "none", "<none>")


class SlcError(Exception):
    """A check that couldn't read the SLC. ``status`` is one of ``STATUSES``."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def normalize_pin(text: str) -> str:
    """A SHA-256 fingerprint as 64 lowercase hex digits, from any common way of writing it
    (colons, spaces, upper case, an "SHA256 Fingerprint=" prefix). Raises ValueError."""
    raw = (text or "").strip()
    if "=" in raw:
        raw = raw.split("=", 1)[1]
    pin = re.sub(r"[\s:]", "", raw).lower()
    if not _PIN.match(pin):
        raise ValueError("Enter the certificate's SHA-256 fingerprint: 64 hex digits")
    return pin


def check_pin(text: str) -> str:
    """``normalize_pin``, refusing the certificate SLCs ship with. Raises ValueError."""
    pin = normalize_pin(text)
    if pin in FACTORY_PINS:
        raise ValueError(FACTORY_MESSAGE)
    return pin


def pin_display(pin: str) -> str:
    """AB:CD:... form, the way browsers and openssl print a fingerprint."""
    return ":".join(pin[i : i + 2] for i in range(0, len(pin), 2)).upper() if pin else ""


def parse_networks(raw) -> tuple:
    """The networks SLC checks may connect to, from a list of CIDR strings. Raises ValueError."""
    if raw in (None, "", [], ()):
        return ()
    if not isinstance(raw, list | tuple):
        raise ValueError("must be a list of networks such as 10.20.0.0/16")
    out = []
    for item in raw:
        try:
            out.append(ipaddress.ip_network(str(item).strip(), strict=False))
        except ValueError:
            raise ValueError(f"{item!r} isn't a network such as 10.20.0.0/16") from None
    return tuple(out)


def check_address(host: str, networks: tuple = ()) -> str:
    """The address to connect to, or SlcError("no_address") for one the plugin won't use.

    Only addresses inside ``networks`` (from ``parse_networks``) are used, and with none set,
    none are: the administrator names the SLC management networks before any connection.
    An IPv4 address written as IPv6 (::ffff:a.b.c.d, 6to4, Teredo) is checked as IPv4."""
    try:
        ip = ipaddress.ip_address((host or "").split("/")[0].strip())
    except ValueError:
        raise SlcError("no_address", "The SLC has no usable IP address") from None
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is not None:
            ip = embedded
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
    ):
        raise SlcError("no_address", f"The plugin doesn't connect to {ip}") from None
    if not networks:
        raise SlcError(
            "no_address", "No networks are allowed for SLC checks yet; nothing was contacted"
        )
    if not any(ip.version == n.version and ip in n for n in networks):
        raise SlcError("no_address", f"{ip} is outside the networks allowed for SLC checks")
    return str(ip)


def offered_fingerprint(
    host: str, port: int = 443, timeout: float = CONNECT_TIMEOUT, networks: tuple = ()
) -> str:
    """SHA-256 of the certificate the SLC offers now. Only the TLS handshake; nothing is sent."""
    address = check_address(host, networks)
    try:
        pem = ssl.get_server_certificate((address, port), timeout=timeout)
    except (OSError, ssl.SSLError) as exc:
        raise SlcError(
            "unreachable", f"No TLS answer from {address}: {exc.__class__.__name__}"
        ) from None
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def _text(value) -> str:
    text = "" if value is None else str(value)
    return "" if text.strip().lower() in _EMPTY else clean_text(text, VALUE_MAX)


def _timestamp(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class SlcPort:
    number: int
    state: str
    hostname: str = ""
    model: str = ""
    updated: float | None = None  # the SLC's discovery_update_time, Unix seconds


def parse_ports(body) -> dict[int, SlcPort]:
    """``GET /api/v2/ports`` as {port number: SlcPort}. Raises SlcError("bad_response")."""
    items = body.get("ports") if isinstance(body, dict) else body
    if not isinstance(items, list):
        raise SlcError("bad_response", "The SLC's port list wasn't in the expected form")
    out = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("id"))
        except (TypeError, ValueError, OverflowError):
            continue  # U1, U2 and other non-numbered ports
        if not 0 < number <= MAX_PORT:
            continue
        out[number] = SlcPort(
            number=number,
            state=steady_state(_text(item.get("discovery_state"))),
            hostname=_text(item.get("discovery_hostname")),
            model=_text(item.get("discovery_model")),
            updated=_timestamp(item.get("discovery_update_time")),
        )
    return out


def _device_ports(value) -> str:
    """The device-port part of an SLC port list ("1-16,U1" -> "1-16"); U ports don't count."""
    tokens = [t.strip() for t in clean_text(value, 200).split(",")]
    return ",".join(t for t in tokens if t and t.lower() not in _EMPTY and t[:1] not in "Uu")


def login_warnings(user: Mapping | None) -> list[str]:
    """What the SLC says this login can do beyond reading ports."""
    if not isinstance(user, Mapping):
        return []
    out = []
    rights = {r.strip() for r in clean_text(user.get("permissions"), 200).split(",") if r.strip()}
    extra = sorted(rights - {"do"})
    if extra:
        out.append(
            f"The SLC login has rights beyond do ({', '.join(extra)}). "
            "Use a local user with the do right only"
        )
    reach = [
        f"{name} {ports}"
        for name, ports in (
            ("data ports", _device_ports(user.get("data_ports"))),
            ("listen ports", _device_ports(user.get("listen_ports"))),
            ("clear ports", _device_ports(user.get("clear_ports"))),
        )
        if ports
    ]
    if reach:
        out.append(
            f"The SLC login can reach device consoles ({'; '.join(reach)}). "
            "Set its data, listen and clear ports to an unused port such as U1"
        )
    return out


def password_warning(changed: float | None, now: float, max_days: int = PASSWORD_MAX_DAYS) -> str:
    """A warning when the SLC password is older than ``max_days``, or its age isn't known."""
    if changed is None:
        return "The SLC password's age isn't known; record when it was last changed"
    days = int((now - changed) // 86400)
    if days > max_days:
        return f"The SLC password is {days} days old; change it on the SLCs and here"
    return ""


@dataclass
class SlcRead:
    ports: dict[int, SlcPort]
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0


def _cut(sock) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)  # wakes a read waiting in another thread
    except (OSError, ValueError):
        pass  # already closed


def _pool(address: str, pin: str):
    import urllib3
    from urllib3.connection import HTTPSConnection

    timers: list[threading.Timer] = []

    class Connection(HTTPSConnection):
        def connect(self):
            super().connect()
            timer = threading.Timer(CONNECTION_SECONDS, _cut, (self.sock,))
            timer.daemon = True
            timer.start()
            timers.append(timer)

    class Pool(urllib3.HTTPSConnectionPool):
        ConnectionCls = Connection

        def close(self):
            for timer in timers:
                timer.cancel()
            super().close()

    # The pin replaces CA and host name checks. urllib3 compares it right after the handshake,
    # before any request, so a mismatched certificate never sees the login.
    return Pool(
        address,
        port=443,
        cert_reqs="CERT_NONE",
        assert_hostname=False,
        assert_fingerprint=pin,
        retries=False,
        timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT),
    )


def _request(pool, method: str, path: str, token: str | None = None, body=None):
    import urllib3

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["X-auth-token"] = token
    try:
        r = pool.request(
            method,
            API + path,
            headers=headers,
            body=json.dumps(body) if body is not None else None,
            preload_content=False,
            decode_content=False,  # a small compressed answer could expand without limit
        )
        data = r.read(MAX_BODY + 1, decode_content=False)
        if len(data) > MAX_BODY:
            r.close()
            raise SlcError("bad_response", "The SLC's answer was too large")
        r.release_conn()
    except urllib3.exceptions.SSLError as exc:
        if "fingerprint" in str(exc).lower():
            raise SlcError(
                "pin_mismatch", "The SLC's certificate doesn't match the pin; no login was sent"
            ) from None
        raise SlcError("unreachable", "TLS with the SLC failed") from None
    except urllib3.exceptions.HTTPError as exc:
        raise SlcError("unreachable", f"The SLC didn't answer: {exc.__class__.__name__}") from None
    return r.status, data


def _json(data: bytes):
    try:
        return json.loads(data or b"null")
    except (ValueError, RecursionError):
        raise SlcError("bad_response", "The SLC's answer wasn't JSON") from None


def read_ports(
    host: str,
    pin: str,
    username: str,
    password: str,
    pool_factory: Callable | None = None,
    clock: Callable[[], float] = time.monotonic,
    networks: tuple = (),
) -> SlcRead:
    """Log in, read the port list once, log out. Raises SlcError."""
    if not pin:
        raise SlcError("awaiting_pin", "No certificate is pinned for this SLC")
    if not username or not password:
        raise SlcError("no_login", "No SLC login is configured")
    pin = normalize_pin(pin)
    if pin in FACTORY_PINS:
        raise SlcError("awaiting_pin", f"{FACTORY_MESSAGE}. No login was sent")
    address = check_address(host, networks)
    pool = (pool_factory or _pool)(address, pin)
    try:
        return _read_session(pool, username, password, clock)
    finally:
        pool.close()


def _read_session(pool, username: str, password: str, clock: Callable[[], float]) -> SlcRead:
    started = clock()
    status, data = _request(
        pool, "POST", "/user/login", body={"username": username, "password": password}
    )
    if status != 200:
        raise SlcError("login_failed", f"The SLC refused the login (HTTP {status})")
    answer = _json(data)
    token = answer.get("token") if isinstance(answer, dict) else None
    if not isinstance(token, str) or not _TOKEN.match(token):
        raise SlcError("bad_response", "The SLC's login answer had no session token")
    try:
        status, data = _request(pool, "GET", "/ports", token)
        if status in (401, 403):
            raise SlcError(
                "read_refused",
                f"The SLC refused the port read (HTTP {status}). The login needs the do right",
            )
        if status != 200:
            raise SlcError("bad_response", f"The SLC answered the port read with HTTP {status}")
        ports = parse_ports(_json(data))
    finally:
        try:
            _request(pool, "DELETE", "/user/login", token)
        except SlcError:
            pass  # the session expires on its own in 30 minutes
    return SlcRead(ports, login_warnings(answer.get("user")), round(clock() - started, 2))


def job(call: Callable, *args, **kwargs) -> Callable:
    """A call for ``read_many``. Unlike a ``functools.partial``, printing it shows no login."""
    return lambda: call(*args, **kwargs)


def read_many(jobs: Mapping[str, Callable[[], SlcRead]], workers: int = WORKERS) -> dict:
    """Run several reads a few at a time. {key: SlcRead or SlcError}. An answer that breaks one
    read is that SLC's error; the others still finish."""

    def one(fn):
        try:
            return fn()
        except SlcError as exc:
            return exc
        except Exception as exc:  # noqa: BLE001 - names only the type: the text may quote the answer
            return SlcError(
                "bad_response", f"The SLC's answer couldn't be read ({exc.__class__.__name__})"
            )

    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
        futures = {key: pool.submit(one, fn) for key, fn in jobs.items()}
        return {key: f.result() for key, f in futures.items()}


def _norm(value: str) -> str:
    return (value or "").strip().lower()


@dataclass(frozen=True)
class Mismatch:
    port: int
    kind: str  # "state" or "device"
    percepxion: str
    slc: str

    def key(self) -> str:
        return str(self.port)

    def values(self) -> list[str]:
        return [self.kind, self.percepxion, self.slc]


@dataclass
class Comparison:
    mismatches: list[Mismatch]
    unsettled: set[int]  # changed on the SLC too recently to compare
    compared: set[int]


def compare(
    percepxion: Mapping[int, object],
    slc: Mapping[int, SlcPort],
    now: float,
    settle: float = SETTLE_SECONDS,
) -> Comparison:
    """Ports where Percepxion and the SLC disagree.

    ``percepxion``: {port number: object with ``state`` and ``hostname``}, from port search.
    State is compared on every port; the attached device's hostname only when both sides give
    the same attached state and a hostname. Ports Percepxion has but the SLC doesn't list are
    ignored; ports the SLC lists but Percepxion doesn't are a state mismatch."""
    mismatches, unsettled, compared = [], set(), set()
    for number in sorted(slc):
        port = slc[number]
        if port.updated is not None and 0 <= now - port.updated < settle:
            unsettled.add(number)
            continue
        if port.updated is not None and port.updated - now > CLOCK_AHEAD_SECONDS:
            pass  # the SLC's clock is ahead; its timestamp says nothing about settling
        elif port.updated is not None and now < port.updated:
            unsettled.add(number)
            continue
        compared.add(number)
        px = percepxion.get(number)
        px_state = getattr(px, "state", "") if px is not None else ""
        px_host = getattr(px, "hostname", "") if px is not None else ""
        if px is None:
            mismatches.append(Mismatch(number, "state", "Not reported", port.state or "Unknown"))
        elif _norm(px_state) != _norm(port.state):
            mismatches.append(
                Mismatch(number, "state", _text(px_state) or "Unknown", port.state or "Unknown")
            )
        elif (
            _norm(port.state) not in ("", "disconnected")
            and _norm(px_host)
            and port.hostname
            and _norm(px_host) != _norm(port.hostname)
        ):
            mismatches.append(Mismatch(number, "device", _text(px_host), port.hostname))
    return Comparison(mismatches, unsettled, compared)


def confirm(
    pending: Mapping | None, mismatches: Iterable[Mismatch]
) -> tuple[list[Mismatch], dict[str, list[str]]]:
    """Mismatches seen on this check and the one before with the same values, and the new
    pending set to store for the next check. ``pending`` is the previous check's return value."""
    previous = pending if isinstance(pending, Mapping) else {}
    current = list(mismatches)
    confirmed = [m for m in current if list(previous.get(m.key()) or []) == m.values()]
    return confirmed, {m.key(): m.values() for m in current}
