# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Metric families and text from stored watch snapshots (no database, no Percepxion)."""

from netbox_lantronix.percepxion.metrics import (
    Drift,
    SlcCheck,
    families,
    render,
    snapshot,
    with_error,
)
from netbox_lantronix.percepxion.records import PxDevice, PxPort

ORG = "org-1"
NOW = 1_800_000_000.0

# exporter-metrics v1 contract: name -> labels, for every metric the plugins serve.
# Dashboards and alert rules select on these; changing one breaks them.
CONTRACT = {
    "percepxion_exporter_build_info": ("version",),
    "percepxion_exporter_up": (),
    "percepxion_exporter_last_success_timestamp_seconds": (),
    "percepxion_exporter_cycle_duration_seconds": (),
    "percepxion_exporter_errors": ("stage",),
    "percepxion_device_info": (
        "device_id",
        "device",
        "model",
        "product_family",
        "dev_type",
        "serial",
    ),
    "percepxion_device_up": ("device_id", "device"),
    "percepxion_device_status": ("device_id", "device", "status"),
    "percepxion_device_firmware_info": ("device_id", "device", "model", "version"),
    "percepxion_device_firmware_on_target": ("device_id", "device", "model", "version", "target"),
    "percepxion_device_last_contact_timestamp_seconds": ("device_id", "device"),
    "percepxion_device_temperature_celsius": ("device_id", "device"),
    "percepxion_device_power_supply_ok": ("device_id", "device", "supply"),
    "percepxion_port_state": ("device_id", "device", "port", "state"),
    "percepxion_port_attached": ("device_id", "device", "port"),
    "percepxion_managed_device_info": (
        "device_id",
        "device",
        "port",
        "hostname",
        "make",
        "os",
        "os_version",
        "model",
    ),
}


def raw_device(device_id="d1", name="slc-a", status="Connected", **attrs):
    return PxDevice.from_api(
        {
            "device_id": device_id,
            "device_name": name,
            "serial_num": "S1",
            "status": status,
            "dev_type": "ltrx_itm",
            "last_contacted": "2026-12-18T04:00:00.123456789Z",
            "tenant": [{"id": ORG}],
            "attributes": {
                "model": "SLC9016",
                "product_family": "SLC",
                "firmware_ver": "9.8.0.0R19",
                "internal_temp": "41.5",
                "power_supply_a": "Ok",
                "power_supply_b": "Fail",
                **attrs,
            },
        }
    )


def raw_port(number, state, device_id="d1", hostname="", **hw):
    return PxPort.from_api(
        {
            "parent_device_id": device_id,
            "port_number": str(number),
            "network": {"hostname": hostname},
            "hardware": hw,
            "connection": {"status": state},
            "tenant": [{"id": ORG}],
        }
    )


def stored(**kwargs):
    ports = [
        raw_port(3, "Managed", hostname="edge-switch-01", make="Cisco", model="WS-C3560CG-8TC-S"),
        raw_port(14, "Disconnected", hostname="old-switch", make="Cisco"),
    ]
    return snapshot([raw_device()], ports, {"d1"}, ORG, NOW, 0.7, **kwargs)


def by_name(fams):
    return {f.name: f for f in fams}


def test_device_record_reads_health_fields():
    d = raw_device()
    assert (d.status, d.dev_type, d.temperature) == ("Connected", "ltrx_itm", 41.5)
    assert d.power_supplies == (("a", True), ("b", False))
    assert d.last_contact == 1797566400.123456


def test_every_served_metric_matches_the_exporter_contract():
    fams = families([(stored(), 300)], now=NOW, version="1.0", firmware_targets={"SLC": "9.8"})
    served = by_name(fams)
    for name, labels in CONTRACT.items():
        assert name in served, name
        assert served[name].labels == labels, name


def test_snapshot_keeps_state_decides_attachment():
    fams = by_name(families([(stored(), 300)], now=NOW))
    attached = {v[2]: x for v, x in fams["percepxion_port_attached"].samples}
    assert attached == {"3": 1.0, "14": 0.0}
    # Port 14 kept an old hostname in port search; it isn't reported as a managed device.
    info = fams["percepxion_managed_device_info"].samples
    assert [v[2:4] for v, _ in info] == [("3", "edge-switch-01")]
    states = {v[3]: x for v, x in fams["percepxion_port_state"].samples if v[2] == "3"}
    assert states["Managed"] == 1.0 and sum(states.values()) == 1.0


def test_other_organizations_and_unlinked_devices_are_left_out():
    other = PxDevice.from_api({"device_id": "d9", "tenant": [{"id": "org-2"}]})
    snap = snapshot(
        [raw_device(), other], [raw_port(1, "Managed", device_id="d9")], {"d1", "d9"}, ORG, NOW
    )
    assert set(snap["devices"]) == {"d1"} and snap["ports"] == {}


def test_up_follows_the_oldest_source():
    fresh, old = stored(), {**stored(), "last_success": NOW - 1000}
    assert by_name(families([(fresh, 300)], now=NOW))["percepxion_exporter_up"].samples == [((), 1)]
    fams = by_name(families([(fresh, 300), (old, 300)], now=NOW))
    assert fams["percepxion_exporter_up"].samples == [((), 0)]
    assert fams["percepxion_exporter_last_success_timestamp_seconds"].samples == [((), NOW - 1000)]
    none_yet = by_name(families([(None, 300)], now=NOW))
    assert none_yet["percepxion_exporter_up"].samples == [((), 0)]
    assert "percepxion_exporter_last_success_timestamp_seconds" not in none_yet


def test_errors_count_up_and_keep_the_last_good_read():
    snap = with_error(with_error(stored(), "port_search"), "login")
    assert snap["last_success"] == NOW and snap["devices"]
    errors = dict(by_name(families([(snap, 300)], now=NOW))["percepxion_exporter_errors"].samples)
    assert errors[("port_search",)] == 1 and errors[("login",)] == 1
    assert errors[("device_search",)] == 0
    assert stored(previous=snap)["errors"] == snap["errors"]  # carried into the next read


def test_firmware_target_by_model_or_family():
    fams = by_name(families([(stored(), 300)], now=NOW, firmware_targets={"SLC": "9.8.0.0R19"}))
    (sample,) = fams["percepxion_device_firmware_on_target"].samples
    assert sample == (("d1", "slc-a", "SLC9016", "9.8.0.0R19", "9.8.0.0R19"), 1)
    assert not by_name(families([(stored(), 300)], now=NOW))[
        "percepxion_device_firmware_on_target"
    ].samples


def test_a_device_in_two_sources_is_reported_once():
    fams = by_name(families([(stored(), 300), (stored(), 300)], now=NOW))
    assert len(fams["percepxion_device_up"].samples) == 1


def test_drift_metric_and_text_format():
    drift = [Drift("d1", "slc-a", "14", "disconnected")]
    text = render(families([(stored(), 300)], drift, now=NOW, version="1.0"))
    assert (
        'lantronix_cable_drift{device_id="d1",device="slc-a",port="14",kind="disconnected"} 1.0'
        in text
    )
    assert "# TYPE percepxion_exporter_errors_total counter" in text
    assert 'percepxion_exporter_errors_total{stage="login"} 0.0' in text
    assert "percepxion_exporter_up 1.0" in text
    assert text.endswith("\n")


def test_direct_check_metrics():
    px = [Drift("d1", "slc-a", "3", "state")]
    checks = [SlcCheck("d1", "slc-a", "ok", NOW - 60), SlcCheck("d2", "slc-b", "pin_mismatch")]
    fams = by_name(families([(stored(), 300)], now=NOW, percepxion_drift=px, slc_checks=checks))
    assert fams["lantronix_percepxion_drift"].samples == [(("d1", "slc-a", "3", "state"), 1.0)]
    assert fams["lantronix_percepxion_drift"].labels == ("device_id", "device", "port", "kind")
    up = dict(fams["lantronix_slc_check_up"].samples)
    assert up == {("d1", "slc-a"): 1.0, ("d2", "slc-b"): 0.0}
    last = fams["lantronix_slc_check_last_success_timestamp_seconds"].samples
    assert last == [(("d1", "slc-a"), NOW - 60)]
    # With the check off everywhere the families are served empty, so queries don't error.
    empty = by_name(families([(stored(), 300)], now=NOW))
    assert empty["lantronix_slc_check_up"].samples == []


def test_label_values_are_escaped_and_cleaned():
    dev = raw_device(name='a"b\\c\nd\u202e')
    snap = snapshot([dev], [], {"d1"}, ORG, NOW)
    text = render(families([(snap, 300)], now=NOW))
    line = next(x for x in text.splitlines() if x.startswith("percepxion_device_up{"))
    assert "\u202e" not in line and "\n" not in line
    assert '\\"' in line and "\\\\" in line
