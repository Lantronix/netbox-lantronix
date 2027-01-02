# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Direct SLC check: pinned read, login rights, comparison (no database, no network)."""

import json
from types import SimpleNamespace

import pytest
import urllib3

from netbox_lantronix.percepxion.slccheck import (
    FACTORY_PINS,
    MAX_BODY,
    SETTLE_SECONDS,
    Mismatch,
    SlcError,
    SlcPort,
    check_address,
    check_pin,
    compare,
    confirm,
    job,
    login_warnings,
    normalize_pin,
    parse_networks,
    parse_ports,
    password_warning,
    pin_display,
    read_many,
    read_ports,
)

PIN = "ab" * 32
NOW = 1_800_000_000.0
DO_ONLY = {
    "username": "portcheck",
    "permissions": "do",
    "data_ports": "U1",
    "listen_ports": "U1",
    "clear_ports": "U1",
}
SYSADMIN = {
    "username": "sysadmin",
    "permissions": "ad,nt,sv,do,po",
    "data_ports": "1-16,U1,U2",
    "listen_ports": "1-16,U1,U2",
    "clear_ports": "1-16,U1,U2",
}
# Shape of GET /api/v2/ports on 9.8.0.0, trimmed to the fields the check reads.
PORTS = {
    "total_ports": 3,
    "ports": [
        {
            "id": 3,
            "status": "Managed",
            "discovery_state": "Managed",
            "discovery_update_time": "2026-12-17T21:40:39-05:00",
            "discovery_model": "WS-C3560CG-8TC-S",
            "discovery_hostname": "edge-switch-01",
        },
        {
            "id": 14,
            "status": "Idle",
            "discovery_state": "Disconnected",
            "discovery_update_time": "2026-12-17T21:39:29-05:00",
            "discovery_model": "null",
            "discovery_hostname": "null",
        },
        {"id": "U1", "discovery_state": "null"},
    ],
}


class FakeResponse:
    def __init__(self, status, data):
        self.status, self.data = status, data

    def read(self, amt, decode_content=None):
        return self.data[:amt]

    def close(self):
        pass

    release_conn = close


class FakePool:
    """Records every request; answers from a table keyed by (method, path)."""

    def __init__(self, answers=None, fail=None):
        self.answers = answers or {}
        self.fail = fail
        self.calls = []
        self.closed = False

    def close(self):
        self.closed = True

    def request(self, method, url, headers=None, body=None, **kw):
        assert kw == {"preload_content": False, "decode_content": False}
        self.calls.append((method, url, headers or {}, body))
        if self.fail:
            raise self.fail
        status, data = self.answers.get((method, url), (404, b"{}"))
        return FakeResponse(status, data)


def answers(user=DO_ONLY, ports_status=200):
    return {
        ("POST", "/api/v2/user/login"): (
            200,
            json.dumps({"token": "t0k", "expires_in": 1800, "user": user}).encode(),
        ),
        ("GET", "/api/v2/ports"): (ports_status, json.dumps(PORTS).encode()),
        ("DELETE", "/api/v2/user/login"): (200, b"{}"),
    }


NETS = parse_networks(["192.0.2.0/24", "2001:db8::/32"])


def read(pool, **kw):
    args = {
        "host": "192.0.2.10",
        "pin": PIN,
        "username": "portcheck",
        "password": "pw",
        "networks": NETS,
    }
    args.update(kw)
    return read_ports(**args, pool_factory=lambda address, pin: pool)


def test_pin_formats():
    colons = ":".join(["AB"] * 32)
    assert normalize_pin(colons) == PIN
    assert normalize_pin(f"sha256 Fingerprint={colons}") == PIN
    assert pin_display(PIN).startswith("AB:AB:")
    for bad in ("", "abc", "zz" * 32):
        with pytest.raises(ValueError):
            normalize_pin(bad)


def test_addresses_the_plugin_refuses():
    assert check_address("192.0.2.10/24", NETS) == "192.0.2.10"
    refused = (
        "127.0.0.1",
        "::1",
        "169.254.1.1",
        "fe80::1",
        "0.0.0.0",  # noqa: S104
        "224.0.0.1",
        "240.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "2002:7f00:1::",  # 6to4 for 127.0.0.1
        "fec0::1",
        "slc-a",
    )
    for bad in refused:
        with pytest.raises(SlcError) as err:
            check_address(bad, NETS)
        assert err.value.status == "no_address", bad
    # IPv4 written as IPv6 is checked as IPv4, against the IPv4 networks.
    assert check_address("::ffff:192.0.2.10", NETS) == "192.0.2.10"


def test_no_networks_means_no_connection():
    with pytest.raises(SlcError) as err:
        check_address("192.0.2.10")
    assert "No networks are allowed" in str(err.value)
    pool = FakePool(answers())
    with pytest.raises(SlcError):
        read(pool, networks=())
    assert pool.calls == []


def test_allowed_networks():
    nets = NETS
    assert check_address("192.0.2.10", nets) == "192.0.2.10"
    assert check_address("2001:db8::5", nets) == "2001:db8::5"
    with pytest.raises(SlcError) as err:
        check_address("198.51.100.7", nets)
    assert "outside the networks" in str(err.value)
    assert parse_networks(None) == ()
    for bad in ("10.0.0.0/8", ["not-a-net"]):
        with pytest.raises(ValueError):
            parse_networks(bad)
    pool = FakePool(answers())
    with pytest.raises(SlcError):
        read(pool, host="198.51.100.7", networks=nets)
    assert pool.calls == []


def test_one_session_read_then_logout():
    pool = FakePool(answers())
    result = read(pool)
    assert [c[:2] for c in pool.calls] == [
        ("POST", "/api/v2/user/login"),
        ("GET", "/api/v2/ports"),
        ("DELETE", "/api/v2/user/login"),
    ]
    assert pool.calls[1][2]["X-auth-token"] == "t0k"
    assert sorted(result.ports) == [3, 14]
    assert result.ports[14].hostname == "" and result.ports[3].hostname == "edge-switch-01"
    assert result.warnings == []
    assert pool.closed


def test_logout_follows_a_refused_read():
    pool = FakePool(answers(ports_status=403))
    with pytest.raises(SlcError) as err:
        read(pool)
    assert err.value.status == "read_refused"
    assert pool.calls[-1][:2] == ("DELETE", "/api/v2/user/login")


def test_pin_mismatch_sends_nothing_further():
    fail = urllib3.exceptions.SSLError("Fingerprints did not match. Expected ab..., got cd...")
    pool = FakePool(fail=fail)
    with pytest.raises(SlcError) as err:
        read(pool)
    assert err.value.status == "pin_mismatch"
    assert len(pool.calls) == 1  # the login attempt that the TLS layer stopped


def test_no_pin_or_no_login_means_no_connection():
    pool = FakePool(answers())
    for kw, status in (({"pin": ""}, "awaiting_pin"), ({"password": ""}, "no_login")):
        with pytest.raises(SlcError) as err:
            read(pool, **kw)
        assert err.value.status == status
    assert pool.calls == []


def test_unreachable_and_refused_login():
    with pytest.raises(SlcError) as err:
        read(FakePool(fail=urllib3.exceptions.ConnectTimeoutError("timed out")))
    assert err.value.status == "unreachable"
    refused = answers()
    refused[("POST", "/api/v2/user/login")] = (401, b'{"code": "UNAUTHORIZED"}')
    with pytest.raises(SlcError) as err:
        read(FakePool(refused))
    assert err.value.status == "login_failed"
    assert "pw" not in str(err.value)


def test_rights_warnings():
    assert login_warnings(DO_ONLY) == []
    warnings = login_warnings(SYSADMIN)
    assert "rights beyond do (ad, nt, po, sv)" in warnings[0]
    assert "(data ports 1-16; listen ports 1-16; clear ports 1-16)" in warnings[1]
    pool = FakePool(answers(user=SYSADMIN))
    assert len(read(pool).warnings) == 2


def test_no_login_is_sent_for_a_pin_on_the_factory_certificate():
    (factory,) = FACTORY_PINS
    pool = FakePool(answers())
    with pytest.raises(SlcError) as err:
        read(pool, pin=pin_display(factory))
    assert err.value.status == "awaiting_pin" and pool.calls == []
    with pytest.raises(ValueError, match="own certificate"):
        check_pin(pin_display(factory))
    assert check_pin(pin_display(PIN)) == PIN


def test_text_the_slc_sends_about_its_login_is_cleaned():
    warnings = login_warnings(
        {"permissions": "do,ad\x00\ud800", "data_ports": "1\x1b[2J" + "9" * 900}
    )
    assert len(warnings) == 2
    for text in warnings:
        text.encode()
        assert "\x00" not in text and "\x1b" not in text and len(text) < 500


def test_password_age():
    assert password_warning(NOW - 10 * 86400, NOW) == ""
    assert "120 days old" in password_warning(NOW - 120 * 86400, NOW)
    assert "isn't known" in password_warning(None, NOW)


def test_parse_ports_rejects_other_shapes():
    with pytest.raises(SlcError):
        parse_ports({"message": "nope"})
    assert parse_ports([{"id": 2, "discovery_state": "Unidentified"}])[2].state == "Unidentified"
    assert parse_ports([{"id": 2, "discovery_state": "Identifying"}])[2].state == "Unidentified"
    odd = [{"id": n} for n in (float("inf"), float("nan"), 0, -1, 1000, 99999999, None, [1])]
    assert parse_ports([*odd, {"id": 48}]).keys() == {48}
    early = parse_ports([{"id": 2, "discovery_update_time": "0001-01-01T00:00:00"}])
    assert early[2].updated is None or early[2].updated < 0


def test_answers_that_break_the_read_are_that_slcs_error():
    login, ports = ("POST", "/api/v2/user/login"), ("GET", "/api/v2/ports")
    for key, body in (
        (login, b'{"token": "a\\nX-Evil: 1"}'),
        (login, b'{"token": {"a": 1}}'),
        (login, b"[" * 200_000),
        (ports, b"[" * 200_000),
        (ports, b" " * (MAX_BODY + 1)),
    ):
        pool = FakePool({**answers(), key: (200, body)})
        with pytest.raises(SlcError) as err:
            read(pool)
        assert err.value.status == "bad_response"
        assert pool.closed


def px(state, hostname=""):
    return SimpleNamespace(state=state, hostname=hostname)


def test_compare_states_and_devices():
    old = NOW - 3600
    slc = {
        1: SlcPort(1, "Managed", "edge-01", updated=old),
        2: SlcPort(2, "Disconnected", updated=old),
        3: SlcPort(3, "Managed", "edge-03", updated=old),
        4: SlcPort(4, "Managed", "edge-04", updated=old),
        5: SlcPort(5, "Unidentified", updated=old),
    }
    percepxion = {
        1: px("Managed", "edge-01"),
        2: px("Managed", "edge-02"),  # Percepxion missed the disconnect
        3: px("managed", "EDGE-03"),  # case doesn't count
        4: px("Managed", "edge-99"),  # a different device behind the same state
    }
    result = compare(percepxion, slc, NOW)
    assert result.mismatches == [
        Mismatch(2, "state", "Managed", "Disconnected"),
        Mismatch(4, "device", "edge-99", "edge-04"),
        Mismatch(5, "state", "Not reported", "Unidentified"),
    ]
    assert result.compared == {1, 2, 3, 4, 5}


def test_recent_changes_wait():
    slc = {
        1: SlcPort(1, "Disconnected", updated=NOW - SETTLE_SECONDS + 5),
        2: SlcPort(2, "Disconnected", updated=NOW + 60),  # SLC clock a minute ahead
        3: SlcPort(3, "Disconnected", updated=NOW + 86400),  # far ahead: timestamp ignored
        4: SlcPort(4, "Disconnected"),  # no timestamp
    }
    percepxion = {n: px("Managed", "x") for n in slc}
    result = compare(percepxion, slc, NOW)
    assert result.unsettled == {1, 2}
    assert [m.port for m in result.mismatches] == [3, 4]


def test_two_matching_checks_before_drift():
    first = [Mismatch(2, "state", "Managed", "Disconnected")]
    confirmed, pending = confirm({}, first)
    assert confirmed == [] and pending == {"2": ["state", "Managed", "Disconnected"]}
    confirmed, pending = confirm(pending, first)
    assert confirmed == first
    # A different value on the next check starts over.
    changed = [Mismatch(2, "state", "Managed", "Unidentified")]
    assert confirm(pending, changed)[0] == []
    assert confirm(pending, [])[1] == {}
    assert confirm("not a dict", first)[0] == []


def test_read_many_keeps_errors_per_slc():
    def ok():
        return "read"

    def bad():
        raise SlcError("unreachable", "down")

    def broken():
        raise TypeError("secret text from the answer")

    out = read_many({"a": ok, "b": bad, "c": broken})
    assert out["a"] == "read" and out["b"].status == "unreachable"
    assert out["c"].status == "bad_response" and "secret" not in str(out["c"])
    assert read_many({}) == {}


def test_a_job_doesnt_show_its_login():
    call = job(lambda *a, **kw: (a, kw), "192.0.2.10", password="hunter2")
    assert call() == (("192.0.2.10",), {"password": "hunter2"})
    assert "hunter2" not in repr(call)
