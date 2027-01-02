"""Write dashboards/lantronix-console-servers.json. Edit this file, not the JSON, then run:

    python3 monitoring/grafana/build_dashboard.py

The dashboard uses only metrics the Lantronix plugins serve (exporter-metrics v1 names plus
the lantronix_* metrics) and the data source uid that provisioning sets.
"""

import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "lantronix-prometheus"}
SEL = '{device=~"$device"}'
OUT = Path(__file__).parent / "dashboards" / "lantronix-console-servers.json"
YES_NO = [
    {
        "type": "value",
        "options": {
            "0": {"text": "No", "color": "red", "index": 0},
            "1": {"text": "Yes", "color": "green", "index": 1},
        },
    }
]

_ids = iter(range(1, 1000))


def target(expr, ref="A", table=False, legend=None):
    t = {"datasource": DS, "expr": expr, "refId": ref}
    if table:
        t.update(instant=True, range=False, format="table")
    else:
        t.update(range=True, legendFormat=legend or "__auto")
    return t


def stat(title, expr, x, y, w=6, unit="none", steps=None, mappings=None, description=""):
    return {
        "id": next(_ids),
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": 4},
        "targets": [target(expr, table=False)],
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "value",
            "graphMode": "none",
            "textMode": "value",
            "justifyMode": "center",
        },
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "mappings": mappings or [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": steps or [{"color": "blue", "value": None}],
                },
            },
            "overrides": [],
        },
    }


def table(title, targets, x, y, w, h, transformations, overrides=(), description=""):
    return {
        "id": next(_ids),
        "type": "table",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": targets,
        "transformations": transformations,
        "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
        "fieldConfig": {"defaults": {}, "overrides": list(overrides)},
    }


def series(title, targets, x, y, w, h, unit="none", description=""):
    return {
        "id": next(_ids),
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": targets,
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        "fieldConfig": {
            "defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 0}},
            "overrides": [],
        },
    }


def row(title, y):
    return {
        "id": next(_ids),
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
        "panels": [],
    }


def labels_only(keep, rename, order=None):
    """organize: keep the listed label columns (renamed) and the value columns given."""
    return {
        "id": "organize",
        "options": {
            "excludeByName": {"Time": True, "__name__": True, "job": True, "instance": True},
            "includeByName": {k: True for k in keep},
            "renameByName": rename,
            "indexByName": {k: i for i, k in enumerate(order or keep)},
        },
    }


def column_mapping(name, mappings, color=False):
    props = [{"id": "mappings", "value": mappings}]
    if color:
        props.append({"id": "custom.cellOptions", "value": {"type": "color-text"}})
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


def column_unit(name, unit):
    return {
        "matcher": {"id": "byName", "options": name},
        "properties": [{"id": "unit", "value": unit}],
    }


def build():
    panels = []
    y = 0
    panels.append(row("Fleet", y))
    y += 1
    red_if_any = [{"color": "green", "value": None}, {"color": "red", "value": 1}]
    orange_if_any = [{"color": "green", "value": None}, {"color": "orange", "value": 1}]
    panels += [
        stat("Console servers", f"count(percepxion_device_info{SEL}) or vector(0)", 0, y),
        stat(
            "Connected",
            f"sum(percepxion_device_up{SEL}) or vector(0)",
            6,
            y,
            steps=[{"color": "green", "value": None}],
        ),
        stat(
            "Not connected",
            f"count(percepxion_device_up{SEL} == 0) or vector(0)",
            12,
            y,
            steps=red_if_any,
        ),
        stat(
            "Attached ports",
            f"sum(percepxion_port_attached{SEL}) or vector(0)",
            18,
            y,
            description="Ports with a device attached (any state but Disconnected)",
        ),
        stat(
            "Cable drift",
            f"count(lantronix_cable_drift{SEL}) or vector(0)",
            0,
            y + 4,
            steps=orange_if_any,
            description="Ports where the recorded console cable and the SLC's report disagree",
        ),
        stat(
            "Out of step",
            f"count(lantronix_percepxion_drift{SEL}) or vector(0)",
            6,
            y + 4,
            steps=orange_if_any,
            description="Percepxion drift: ports where Percepxion and the SLC itself disagree "
            "(direct SLC check)",
        ),
        stat(
            "Data age",
            "time() - max(percepxion_exporter_last_success_timestamp_seconds)",
            12,
            y + 4,
            unit="s",
            steps=[
                {"color": "green", "value": None},
                {"color": "orange", "value": 900},
                {"color": "red", "value": 3600},
            ],
            description="Time since the plugin's change watch last read Percepxion",
        ),
        stat(
            "Metrics fresh",
            "min(percepxion_exporter_up)",
            18,
            y + 4,
            mappings=YES_NO,
            steps=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
        ),
    ]
    y += 8

    panels.append(row("Console servers", y))
    y += 1
    servers = [
        target(f"max by (device, model, serial) (percepxion_device_info{SEL})", "A", True),
        target(f"max by (device) (percepxion_device_up{SEL})", "B", True),
        target(f"max by (device, version) (percepxion_device_firmware_info{SEL})", "C", True),
        target(f"max by (device) (percepxion_device_firmware_on_target{SEL})", "D", True),
        target(f"max by (device) (percepxion_device_temperature_celsius{SEL})", "E", True),
        target(f"min by (device) (percepxion_device_power_supply_ok{SEL})", "F", True),
        target(
            f"max by (device) (percepxion_device_last_contact_timestamp_seconds{SEL}) * 1000",
            "G",
            True,
        ),
        target(f"max by (device) (lantronix_slc_check_up{SEL})", "H", True),
    ]
    order = [
        "device",
        "model",
        "serial",
        "Value #B",
        "version",
        "Value #D",
        "Value #E",
        "Value #F",
        "Value #G",
        "Value #H",
    ]
    rename = {
        "device": "Console server",
        "model": "Model",
        "serial": "Serial",
        "Value #B": "Connected",
        "version": "Firmware",
        "Value #D": "On target",
        "Value #E": "Temperature",
        "Value #F": "Supplies OK",
        "Value #G": "Last contact",
        "Value #H": "Direct check",
    }
    panels.append(
        table(
            "Console servers",
            servers,
            0,
            y,
            24,
            9,
            [
                {"id": "joinByField", "options": {"byField": "device", "mode": "outer"}},
                labels_only(order, rename),
            ],
            overrides=[
                column_mapping("Connected", YES_NO, color=True),
                column_mapping("On target", YES_NO, color=True),
                column_mapping("Supplies OK", YES_NO, color=True),
                column_mapping("Direct check", YES_NO, color=True),
                column_unit("Temperature", "celsius"),
                column_unit("Last contact", "dateTimeFromNow"),
            ],
            description="One row per console server. On target needs firmware_targets in the "
            "plugin settings; Direct check shows only for SLCs with the direct check on.",
        )
    )
    y += 9

    panels.append(row("Ports", y))
    y += 1
    panels.append(
        table(
            "Ports needing attention",
            [
                target(
                    'percepxion_port_state{device=~"$device",'
                    'state=~"Error|Quarantine|Unknown|Authenticating"} == 1',
                    "A",
                    True,
                )
            ],
            0,
            y,
            8,
            9,
            [
                labels_only(
                    ["device", "port", "state"],
                    {"device": "Console server", "port": "Port", "state": "State"},
                )
            ],
        )
    )
    panels.append(
        table(
            "Attached devices",
            [target(f"percepxion_managed_device_info{SEL}", "A", True)],
            8,
            y,
            16,
            9,
            [
                labels_only(
                    ["device", "port", "hostname", "make", "os", "os_version", "model"],
                    {
                        "device": "Console server",
                        "port": "Port",
                        "hostname": "Hostname",
                        "make": "Make",
                        "os": "OS",
                        "os_version": "OS version",
                        "model": "Model",
                    },
                )
            ],
        )
    )
    y += 9

    panels.append(row("Drift and direct checks", y))
    y += 1
    drift_cols = {"device": "Console server", "port": "Port", "kind": "Kind"}
    panels.append(
        table(
            "Cable drift",
            [target(f"lantronix_cable_drift{SEL}", "A", True)],
            0,
            y,
            8,
            8,
            [labels_only(["device", "port", "kind"], drift_cols)],
            description="Recorded console cable against what the SLC reports. Details and "
            "history: Cable drift in NetBox, the port's Cable drift field in Nautobot.",
        )
    )
    panels.append(
        table(
            "Percepxion drift",
            [target(f"lantronix_percepxion_drift{SEL}", "A", True)],
            8,
            y,
            8,
            8,
            [labels_only(["device", "port", "kind"], drift_cols)],
            description="Percepxion against the SLC's own report, seen on two checks in a row.",
        )
    )
    panels.append(
        table(
            "Direct SLC checks",
            [
                target(f"max by (device) (lantronix_slc_check_up{SEL})", "A", True),
                target(
                    "max by (device) (lantronix_slc_check_last_success_timestamp_seconds"
                    f"{SEL}) * 1000",
                    "B",
                    True,
                ),
            ],
            16,
            y,
            8,
            8,
            [
                {"id": "joinByField", "options": {"byField": "device", "mode": "outer"}},
                labels_only(
                    ["device", "Value #A", "Value #B"],
                    {"device": "Console server", "Value #A": "Read OK", "Value #B": "Last read"},
                ),
            ],
            overrides=[
                column_mapping("Read OK", YES_NO, color=True),
                column_unit("Last read", "dateTimeFromNow"),
            ],
        )
    )
    y += 8

    panels.append(row("Trends", y))
    y += 1
    panels.append(
        series(
            "Ports with a device",
            [target(f"sum by (device) (percepxion_port_attached{SEL})", legend="{{device}}")],
            0,
            y,
            12,
            8,
        )
    )
    panels.append(
        series(
            "Internal temperature",
            [target(f"percepxion_device_temperature_celsius{SEL}", legend="{{device}}")],
            12,
            y,
            12,
            8,
            unit="celsius",
        )
    )
    y += 8
    panels.append(
        series(
            "Open drift",
            [
                target(
                    f"count(lantronix_cable_drift{SEL}) or vector(0)", "A", legend="Cable drift"
                ),
                target(
                    f"count(lantronix_percepxion_drift{SEL}) or vector(0)",
                    "B",
                    legend="Percepxion drift",
                ),
            ],
            0,
            y,
            12,
            8,
        )
    )
    panels.append(
        series(
            "Percepxion read errors per hour",
            [
                target(
                    "sum by (stage) (increase(percepxion_exporter_errors_total[1h]))",
                    legend="{{stage}}",
                )
            ],
            12,
            y,
            12,
            8,
        )
    )

    return {
        "uid": "lantronix-console-servers",
        "title": "Lantronix console servers",
        "description": "SLC console servers, their ports and drift, from the Lantronix "
        "NetBox plugin or Nautobot app metrics.",
        "tags": ["lantronix", "console"],
        "timezone": "browser",
        "editable": False,
        "graphTooltip": 1,
        "refresh": "1m",
        "schemaVersion": 41,
        "version": 1,
        "time": {"from": "now-24h", "to": "now"},
        "templating": {
            "list": [
                {
                    "name": "device",
                    "label": "Console server",
                    "type": "query",
                    "datasource": DS,
                    "query": {
                        "query": "label_values(percepxion_device_info, device)",
                        "refId": "device",
                    },
                    "definition": "label_values(percepxion_device_info, device)",
                    "refresh": 2,
                    "multi": True,
                    "includeAll": True,
                    "allValue": ".*",
                    "current": {"text": ["All"], "value": ["$__all"]},
                    "sort": 1,
                }
            ]
        },
        "annotations": {"list": []},
        "links": [],
        "panels": panels,
    }


if __name__ == "__main__":
    OUT.write_text(json.dumps(build(), indent=2) + "\n")
    print(f"wrote {OUT}")
