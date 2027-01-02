# netbox-lantronix

A NetBox plugin that keeps NetBox current with the Lantronix SLC 9000, SLC 8000 and EMG console servers managed by Percepxion. Nobody has to type console server inventory into NetBox by hand.

On each sync the plugin reads Percepxion and:

- creates the console server in NetBox with the right device type, so its console server ports come from the device type
- labels each console server port with the name configured on the console server, and describes it with the hostname of the attached device
- shows the attached device's make, model, OS and serial on the port, when the console server reports them
- adds an **Open console** button on each port that launches an SSH session through the console server (`ssh://<console server>:<the port's SSH port>`), kept in step with the console server's own settings
- lists anything it couldn't decide, such as an ambiguous model or a name conflict, as findings with a one-click fix

The plugin never writes to Percepxion or to a console server. It reads from Percepxion and writes to NetBox only.

![Console server ports labeled with the name set on the console server and described with the attached device's hostname](https://raw.githubusercontent.com/Lantronix/netbox-lantronix/main/docs/images/console-server-ports.png)

![A console server port showing the attached device reported by Percepxion, with an Open console button](https://raw.githubusercontent.com/Lantronix/netbox-lantronix/main/docs/images/port-attached-device.png)

![Sync findings for console servers whose model could match more than one device type, each with a one-click fix](https://raw.githubusercontent.com/Lantronix/netbox-lantronix/main/docs/images/sync-findings.png)

## Requirements

| | |
|---|---|
| NetBox | 4.6.0 to 4.7.x (the plugin refuses to load on other versions) |
| Python | 3.12 or later |
| RQ worker | A running NetBox worker (`manage.py rqworker`). Scheduled and on-demand syncs run as NetBox background jobs. |
| Percepxion | Percepxion cloud or on-premises, and a Percepxion user with the **tenant_user** role in the organization you sync. No administrator role is needed. Telemetry must be on for each console server, or its port states aren't reported. |
| Device types | Lantronix SLC and EMG device types, imported before the first sync. The definitions are in [`docker/device-types`](docker/device-types). |

### Compatibility

| netbox-lantronix | NetBox |
|---|---|
| 0.3.0 and later | 4.6 and 4.7 |
| 0.1.0 to 0.2.1 | 4.5 and 4.6 |

CI runs the tests against every NetBox minor version the current release supports. It needs no other NetBox plugins, and its one Python dependency, `requests`, already ships with NetBox.

## Install

1. Install the package into the NetBox virtual environment:

   ```
   source /opt/netbox/venv/bin/activate
   pip install netbox-lantronix
   ```

   To pin a version, install `netbox-lantronix==X.Y.Z` with a version from the [releases](https://github.com/Lantronix/netbox-lantronix/releases). For netbox-docker, follow [Docker](#docker) instead of these steps.

2. Enable and configure the plugin in `configuration.py` (see [Configuration](#configuration)).

3. Run the migrations and collect static files:

   ```
   cd /opt/netbox/netbox
   python3 manage.py migrate netbox_lantronix
   python3 manage.py collectstatic --no-input
   ```

4. Restart NetBox and the RQ worker.

5. Create the NetBox user that sync changes are attributed to, for example `percepxion-sync`, and give it permissions (see [Permissions](#permissions)). It doesn't need to log in.

6. Import the device types for your hardware from [`docker/device-types`](docker/device-types) through **Devices > Device Types > Import**.

On the first run the plugin creates the manufacturer `Lantronix`, the platform `lantronix_itmgos` and the device custom field `percepxion_device_id` if they don't exist, and reuses them if they do. These are the same objects the `lantronix.oob` Ansible collection's NetBox playbook uses, so the two can share a NetBox.

## Docker

This builds a NetBox 4.6 image with the plugin, using [netbox-docker](https://github.com/netbox-community/netbox-docker). You need Docker with Compose and a Percepxion user with the **tenant_user** role.

1. Clone both repositories side by side and copy in the plugin's files:

   ```
   git clone -b 5.0.2 --depth 1 https://github.com/netbox-community/netbox-docker.git
   git clone https://github.com/Lantronix/netbox-lantronix.git
   cd netbox-docker
   cp ../netbox-lantronix/docker/docker-compose.override.yml .
   cp ../netbox-lantronix/docker/plugins.py configuration/plugins.py
   cp ../netbox-lantronix/docker/percepxion.env.example env/percepxion.env
   ```

2. Add your Percepxion username and password to `env/percepxion.env`. For on-premises Percepxion, change `PERCEPXION_URL` too.

3. Build and start NetBox. The first start runs the database migrations and can take several minutes.

   ```
   docker compose build
   docker compose up -d
   ```

4. Create your NetBox login:

   ```
   docker compose exec netbox /opt/netbox/netbox/manage.py createsuperuser
   ```

5. Import the device types and create the `percepxion-sync` user, a site and a role. Its permissions are limited to that site, and running it again changes nothing that already exists.

   ```
   docker compose exec netbox /opt/netbox/netbox/manage.py nbshell -c "exec(open('/opt/netbox-lantronix-docker/setup.py').read())"
   ```

6. Open http://localhost:8000 and follow [First sync](#first-sync), with endpoint `percepxion`, site **Console Servers** and role **Console Server**.

To use another port, set `NETBOX_PORT` when you start NetBox. The stack runs as Compose project `netbox-lantronix`, so its containers and database stay separate from any other netbox-docker on the host.

## Configuration

Endpoints and credentials live only in `configuration.py` or the environment, never in the NetBox database.

```python
import os

PLUGINS = ["netbox_lantronix"]

PLUGINS_CONFIG = {
    "netbox_lantronix": {
        # NetBox user that change records are attributed to. Must exist.
        "sync_user": "percepxion-sync",
        "endpoints": {
            # Name you pick here; a Percepxion source in the UI refers to it.
            "percepxion-cloud": {
                "url": "https://api.percepxion.ai/api",  # API base, including /api
                "username": os.environ["PERCEPXION_USERNAME"],
                "password": os.environ["PERCEPXION_PASSWORD"],
                # Optional:
                # "organizations": ["<organization ID>"],  # the only organizations sources may sync
                # "verify": True,                      # TLS verification, on by default
                # "ca_bundle": "/etc/ssl/px-ca.pem",   # CA bundle for on-premises Percepxion
                # "proxy": "http://proxy.example.com:3128",
                # "read_port_config": False,         # don't read each port's SSH port (see Open console)
                # "identify_models": False,          # don't run show sysconfig (see Device models)
                # "taa_models": True,                # your SLC 8000 units are the TAA version
                # "webhook_secrets": [os.environ["PERCEPXION_WEBHOOK_SECRET"]],  # turns on the events URL
            },
        },
        # Optional, for metrics: target firmware by model or product family.
        # "firmware_targets": {"SLC": "9.8.0.0R19"},
        # Optional, chat: Slack or Teams incoming webhooks (see Chat).
        # "chat_webhooks": [{"format": "slack", "url": os.environ["LANTRONIX_SLACK_WEBHOOK"]}],
        # Optional, direct SLC check: the SLC login it uses (see Direct SLC check).
        # "slc_login": {
        #     "username": "portcheck",
        #     "password": os.environ["LANTRONIX_SLC_PASSWORD"],
        #     "password_changed": "2026-12-18",  # warns 90 days after this date
        #     "interval_minutes": 15,            # 5 to 1440
        #     "networks": ["10.20.0.0/16"],      # required: the only networks a check reaches
        # },
    },
}
```

- `url` must use `https://`. The plugin won't load an endpoint that doesn't.
- `username` and `password` are required. They're read when a sync starts and never written to the database, job data, logs or findings.
- A missing key stops the plugin at startup with an error that names the endpoint and the key, never the value.
- `organizations` limits which Percepxion organizations a source on this endpoint may sync. Set it whenever the Percepxion account can see more than one organization. Without it, anyone who can add or edit a source can sync any organization the account can see. A source whose organization isn't listed can't be saved and won't sync.
- `verify` must be `True` or `False`; any other value stops the plugin at startup. Turning it off shows a warning on every source that uses the endpoint.
- `read_port_config` must be `True` or `False`. It is on by default: see [Open console](#open-console).
- `identify_models` must be `True` or `False`. It is on by default: see [Device models](#device-models).
- `taa_models` must be `True` or `False`. It is off by default: see [Device models](#device-models).
- `webhook_secrets` is a list of signing secrets, each at least 32 characters, or one comma-separated string. Set it to turn on the events URL for sources on this endpoint; see [Syncing on change](#syncing-on-change). List two while rotating a secret.
- The plugin never follows HTTP redirects from the endpoint. Set `url` to the address that answers directly.
- Endpoint changes take effect after a NetBox restart.

## First sync

1. In the left sidebar, open **Lantronix > Percepxion > Sources** and click **+** next to Sources.
2. Pick the endpoint and enter the Percepxion organization ID. Then choose the NetBox site and device role for new console servers, the sync interval in minutes (0 turns scheduling off, otherwise at least 5), and the SSH base port (3000 unless you changed it on your console servers).
3. Save, then click **Sync now**. The job appears under the source with its counts and log.
4. Open **Findings**. Each one names the device and the fix.

To keep NetBox current between scheduled syncs, see [Syncing on change](#syncing-on-change).

### Device models

Percepxion reports an SLC's model as its total number of serial ports. It doesn't report the power supplies, an SLC 9000's Ethernet switch module or whether an SLC 8000 has copper or SFP network ports. Several SLC 9000 and SLC 8000 SKUs therefore look the same in Percepxion. The plugin picks the device type in this order:

1. **Type override** for that device, if you set one
2. **`show sysconfig` output** stored in Percepxion, which has the exact model of an SLC 9000, and the power supplies, modules and network ports of an SLC 8000
3. **Model rule** on the source, matching Percepxion model plus RJ45 and USB port counts to one device type, for fleets that buy one variant
4. A **single device type** that matches the port counts
5. **Asking the unit**: when none of these settles an SLC, a full sync has Percepxion run `show sysconfig` on it, waits up to 90 seconds and creates the device in the same run. An answer that comes later is used by the next sync

`show sysconfig` is a read-only command and the only one the plugin can start. It goes only to units that are Connected, not already in NetBox and not settled another way, at most once a day each, as one Percepxion job for all of them. The **tenant_user** role is enough. To turn it off, set `"identify_models": False` on the endpoint.

An **SLC 8000** doesn't report whether it's the standard or the TAA version, which are the same hardware. The plugin uses the standard type (ending in S). Set `"taa_models": True` on the endpoint if you buy TAA units (ending in G), or add an override for a single one. An Ethernet switch module is an add-on and isn't part of the device type.

An **EMG**'s model number in Percepxion already names its port and radio modules, so its type needs no command. The type is the order code the unit was sold under: Wi-Fi and the dial-up modem on an EMG 8500, and an Ethernet switch module on any EMG, are add-ons that don't change it. Every EMG 7500 is a cellular model, also when the unit doesn't detect its modem. An APAC LTE module is reported like any other LTE module, so add an override for an APAC unit, under **Lantronix > Percepxion > Device overrides**.

When none of these settles it, for example while the unit is Disconnected, the device isn't created and an "ambiguous model" finding says what it's waiting for and lists the candidate types. **Create rule** and **Override** on the finding open forms with the Percepxion values filled in and the device type choices limited to those candidates. A combination of modules that isn't sold as one model, such as 32 RJ45 and 16 USB ports on an SLC 8000, has no device type and needs an override.

### What the plugin changes in NetBox

| Object | Plugin writes | Plugin never changes |
|---|---|---|
| Console server (device) | created with name, type, site, role, platform, serial; name kept in step with Percepxion | site, role or type of an existing device |
| Console server port | label (the port's name on the console server), description (attached device hostname) | name, anything else |
| Console cable on a synced port | only with **Manage console cables** on: created and deleted to match what the console server reports, see below | cables that don't end on a console port, such as patch panel cables |
| Port facts panel | attached device make, model, OS, version, serial, last reported time | |

The console server is the source of truth for port labels and descriptions. A label edited by hand in NetBox is overwritten on the next sync. Rename the port on the console server instead.

The plugin matches Percepxion devices to NetBox devices by its own link, then by serial number, then by name. When a serial match is in a different site from the source, or a name match has no serial to confirm it, the link is created as **pending** and nothing is written until someone with the approve permission approves it. A run writes only objects that changed, so a sync with no changes in Percepxion records no change log entries.

### Console cables

Turn on **Manage console cables** on a source to make Percepxion the source of truth for console cables on that source's console server ports. Each sync compares what every console server reports per port with the cables in NetBox:

- A port the console server reports **Disconnected** (no line signals) loses its cable once the time in **Remove cable after no signal for** is up (see below). A port that is Identifying, Unidentified or Authenticating has something plugged in that discovery hasn't named yet, so its cable stays.
- A port with an identified attached device gets a cable to that device's console port. The device is matched on serial number, then on hostname, only among devices in the console server's site that the sync user may change, and only when exactly one matches. The attached device reports its own hostname, so a hostname-only match never replaces another device's cable; that takes a serial match. It moves the device's own cable to a free port only when the serial numbers don't contradict each other. Its console port must be its only one, or the one named Console. A device that shows up on a different port is moved, but only once its old port reports Disconnected: the serial and hostname are the attached device's own claim, so a report alone never pulls a cable off a port that still has something plugged in.
- The plugin never touches a cable that ends on something other than a console port (a patch panel), or a console port cabled outside the sync. Those become findings, as do attached devices that match no NetBox device.
- Ports Percepxion returned no telemetry state for in this run are never changed.

**Remove cable after no signal for** sets how long a cable stays in NetBox after its port loses signal. A device that is powered off looks the same to the console server as a cable that was pulled, so choose the wait that suits your site:

| Value | What happens |
|---|---|
| `0` (default) | The cable is removed at the next sync. NetBox always shows what is connected now, and a device that is powered off has no cable until it is back. |
| `15m`, `4h`, `2d`, `1d 6h` | The cable stays for that long. If the signal comes back first, nothing changes. |
| `never` | The cable stays until you delete it, or the console server reports a different device on the port or the same device on another port. |

The wait starts at the first sync that sees no signal, and the cable is removed at the first sync after it ends, so the schedule on the source sets how exact it is. While a cable is kept, a **Cabled, no signal** finding gives the port and the time. A device that moves to another port doesn't wait: once the new port identifies it, the same sync updates both ports.

Created cables carry the tag `lantronix-discovered`. Every created or removed cable writes a journal entry on the attached device saying which port and why. It's off by default. The sync user also needs `dcim.view/add/delete_cable`.

### Cable drift

Every sync, full or focused, with cable management on or off, compares NetBox's console cables with what each console server reports, port by port, and keeps a record of each difference under **Lantronix > Cable drift**:

| Drift | Meaning |
|---|---|
| Cabled, SLC reports Disconnected | NetBox has a cable on the port; the port has no line signals |
| Device reported, no cable | The port reports a device that matches one NetBox device, and NetBox has no cable there |
| Cabled to a different device | NetBox's cable goes to another device than the one the port reports |

A record names the console server port, what NetBox records and what the console server reports, and when it opened. The next sync that sees the port agree closes it and keeps how long it lasted. With cable management on, the sync fixes what it can before it looks, so the records left are the differences it wasn't allowed to fix (see the findings for why). With **Remove cable after no signal for** set, a cable kept through the wait counts as drift until the signal is back or the cable goes, so a device powered off for maintenance shows here, in chat and as `OOBCableDrift`. Ports with no telemetry state in a run, such as on a console server that's offline, keep their record as it was. A port whose attached device isn't identified, or matches no NetBox device, has no drift: there's nothing to compare. Filter the list with **Open** to see current drift.

## Syncing on change

A full sync reads every console server. Three ways to sync just the console servers that changed, within seconds, all of which run a **focused sync**: it reads port state, port names and SSH settings only for those units and changes only their ports and cables. Requests that arrive while a focused sync waits to start join it, so a burst of changes across a few units becomes one run. A focused sync that finds another sync running waits for it and runs after. It records no findings; the next full sync does.

**Events.** With `webhook_secrets` set on the endpoint, each enabled source has an events URL, shown on the source page:

```
POST /api/plugins/lantronix/sources/<id>/events/
```

It takes signed Percepxion events (webhook-payload v1: HMAC-SHA256 over `<timestamp>.<body>`, headers `X-Percepxion-Timestamp` and `X-Percepxion-Signature: v1=<hex>`) and needs no NetBox token; the signature is the authentication. A port attach, port state or device status event for the source's organization requests a focused sync of that console server and answers 202. Other event types and repeated event IDs answer 204. A bad signature or a timestamp more than 5 minutes off answers 401, a malformed body or another organization's event 400, and a source without secrets 404. Nothing from the event body is logged or stored beyond the device ID. NetBox has to be reachable from whatever sends the events.

**Change watch.** Set **Change watch interval** on a source (1 to 60 minutes, 0 is off) to check every linked console server's port state on that interval and request a focused sync for the ones whose ports changed since the last check. It needs no inbound connection, so it works where nothing can reach NetBox, with one Percepxion port search and one device search per check, a few requests for any fleet size. It also feeds the [metrics](#metrics). With events flowing, leave it off or set it long.

**Sync API.** `POST /api/plugins/lantronix/sources/<id>/sync/` with `{"device_ids": ["<Percepxion device ID>", ...]}` (1 to 500) requests a focused sync and answers 202, even while another sync runs. Without a body it queues a full sync as **Sync now** does: 202 with the job, or 409 when a run is already queued or running. Both need an API token whose user has the sync permission.

## Direct SLC check

Percepxion's view of a port can differ from the SLC's own, for example after an interruption in the SLC's connection to Percepxion. Where NetBox can reach an SLC over HTTPS, the change watch can read the SLC's port list from the SLC itself and compare it with Percepxion's. This is for the SLC 9000: the SLC 8000 and EMG have no port list in their API. It's off until you add an **SLC check** for a console server (Lantronix > SLC checks), and it needs the [change watch](#syncing-on-change) on for the source.

**The login.** The SLC has no read-only right. The least that can read ports is a local user with only the **Device Port Operations** (`do`) right and its data, listen and clear ports set to an unused port such as U1, so it can't open, watch or clear any device console. On each SLC's CLI:

```
set localusers add portcheck group default permissions do dataports U1 listenports U1 clearports U1
```

Set `networks` (required) to your SLCs' management networks: a check never connects, or sends the login, anywhere else, whatever an SLC's IP address is changed to. Loopback, link-local, multicast and reserved addresses are always refused. Set the same password on each SLC and put the login in `slc_login` (see [Configuration](#configuration)), read from the environment like the Percepxion password. It's never stored in the database. After each read the check reports, as a warning, any right or device port the SLC says the login has beyond that. It also warns 90 days after `password_changed`, or when it isn't set. Use a local SLC user: directory logins (TACACS+, RADIUS, LDAP) aren't supported for this check yet.

**The certificate.** SLCs use self-signed certificates, so each check pins the SLC's certificate by SHA-256 fingerprint, and the comparison happens in the TLS handshake: no login is sent to an SLC whose certificate doesn't match. Give each SLC a certificate of its own first: a fingerprint identifies one SLC only when no other SLC has that certificate, which isn't so for the one it ships with. A pin for that one is refused. Paste the fingerprint into the check, with or without colons, from your own record of the certificate (for example `openssl x509 -noout -fingerprint -sha256 -in slc.pem`). If you leave it empty, the first check reads only the certificate the SLC offers, sends nothing else, and shows that fingerprint on the check; compare it with the SLC's before you pin it from **Edit**. A pin holds only for the address it was set for: the address the offered fingerprint was read from, or the SLC's address when you paste one in. If the SLC's address changes (its primary IP or its Percepxion management IP), the check sends no login, shows what the new address offers, and waits for you to pin again; editing an IP address is not enough to redirect the login. A replaced certificate stops the check the same way. **Pin the offered certificate** pins exactly the fingerprint shown on the page; if a later check recorded a different one, the form refuses and shows the new one.

**What a check does.** At most once per `interval_minutes`, right after the change watch's port search, for each SLC Percepxion shows connected: it signs in, reads `GET /api/v2/ports` once, signs out, and compares each port's discovery state, and, when both sides show the same attached state, the attached device's hostname. Up to four SLCs are read at a time; a 16-port SLC takes about 4 seconds. Its address is the device's primary IP, else the management IP Percepxion reports. Loopback and link-local addresses are refused. A port the SLC changed in the last two minutes isn't compared yet.

**Percepxion drift.** A difference seen on two checks in a row, with the same values, opens a record under **Lantronix > Percepxion drift**: the port, what Percepxion shows, what the SLC shows, and when it opened. A check that compares the port and finds agreement closes it with how long it lasted. A check that can't read the SLC leaves records as they are. Turning a check off closes its records. Each opened and resolved record is posted to [chat](#chat).

Each check writes one line to the watch job's log: the SLC, the login used, how many ports it read and how long it took. The SLC's own audit log records each REST login. Its results (when it last ran and read, any warnings, and why it couldn't compare) are on the check's page and in the [metrics](#metrics).

## Chat

Every sync, full or focused, can post console port changes and cable drift to Slack or Microsoft Teams through incoming webhooks. List them in `chat_webhooks` (see [Configuration](#configuration)): `format` is `slack` for a Slack incoming webhook or `teams` for a Teams Workflows webhook, which gets an Adaptive Card. A webhook URL is a credential, so read it from the environment as the Percepxion password is. The plugin refuses to start with an entry that isn't `https://` or names another format.

| Message | When |
|---|---|
| New device on port N | A port with no device now has one |
| Different device on port N | The attached device's model, serial or hostname changed |
| Device removed from port N | A port that had a device now has none (the message names the device that was there) |
| Cable drift on port N | Cable drift opened (see [Cable drift](#cable-drift)) |
| Cable drift resolved on port N | Cable drift closed, with how long it lasted |
| Percepxion out of step on port N | Percepxion drift opened (see [Direct SLC check](#direct-slc-check)) |
| Percepxion back in step on port N | Percepxion drift closed, with how long it lasted |

Each message lists the console server, port, model, hostname and state (or, for drift, what's recorded and what's reported). State changes while a device stays attached, last-seen updates and label edits aren't posted, and neither is anything from a console server's first sync. A run posts at most 20 messages; the rest become one "N more console port changes" message. Values that attached devices report are cut to 100 characters and escaped, so a device can't add mentions, links or formatting. A failed post is logged with its HTTP status, never the URL, and retried once after 5 seconds; it never fails or holds up the sync. Messages are posted after the sync's writes are saved.

## Metrics

`GET /api/plugins/lantronix/metrics/` serves Prometheus metrics for your console servers, built from what each source's change watch last read. A scrape never calls Percepxion. It needs a NetBox API token whose user may view Percepxion sources; a scrape without one is refused. A token reports only what its user may view: sources, devices, cable drift, Percepxion drift and SLC checks, so give the monitoring user view permission on all of them. A console server with no device in NetBox yet is reported to anyone who may view its source. Sources with the change watch off have nothing to report.

```yaml
scrape_configs:
  - job_name: netbox-lantronix
    metrics_path: /api/plugins/lantronix/metrics/
    scheme: https
    authorization:
      type: Token
      credentials_file: /etc/prometheus/netbox-token  # a read-only token
    static_configs:
      - targets: ["netbox.example.com"]
```

Each change watch run adds one Percepxion device search to its port search, for the health values. `percepxion_exporter_up` turns 0 once a source's last read is older than three of its watch intervals, or a source has never been read.

| Metric | Labels | Value |
|---|---|---|
| `percepxion_exporter_up` | | 1 while the change watch has read Percepxion recently |
| `percepxion_exporter_last_success_timestamp_seconds` | | Time of the last successful read |
| `percepxion_exporter_errors_total` | `stage` | Failed reads: `login`, `port_search`, `device_search` |
| `percepxion_device_info` | `device_id`, `device`, `model`, `product_family`, `dev_type`, `serial` | 1 per console server |
| `percepxion_device_up` | `device_id`, `device` | 1 when Percepxion reports it Connected |
| `percepxion_device_status` | `device_id`, `device`, `status` | 1 for the current Percepxion status |
| `percepxion_device_firmware_info`, `percepxion_device_firmware_on_target` | `model`, `version`, and `target` | Running firmware; on target when `firmware_targets` names one for the model or product family |
| `percepxion_device_last_contact_timestamp_seconds`, `percepxion_device_temperature_celsius`, `percepxion_device_power_supply_ok` | `supply` for the last | Health from Percepxion's device record |
| `percepxion_port_state` | `device_id`, `device`, `port`, `state` | 1 for the port's discovery state, 0 for the others |
| `percepxion_port_attached` | `device_id`, `device`, `port` | 1 unless the port is Disconnected |
| `percepxion_managed_device_info` | plus `hostname`, `make`, `os`, `os_version`, `model` | 1 per attached device |
| `lantronix_cable_drift` | `device_id`, `device`, `port`, `kind` | 1 per open cable drift |
| `lantronix_percepxion_drift` | `device_id`, `device`, `port`, `kind` | 1 per open Percepxion drift (`state` or `device`) |
| `lantronix_slc_check_up` | `device_id`, `device` | 1 when the last direct check read the SLC, per enabled check |
| `lantronix_slc_check_last_success_timestamp_seconds` | `device_id`, `device` | Time of the last direct check that read the SLC |

The names and labels are a stable contract, so dashboards and alert rules built on them keep working across releases. Port sessions and managed-device uptime, CPU, memory and onboarded time need per-unit telemetry reads, which the watch doesn't make, so they aren't served.

Set `firmware_targets` in the plugin configuration to report firmware drift: `{"SLC9016": "9.8.0.0R19", "SLC": "9.8.0.0R19"}`, keyed by model or product family.

### Monitoring package

The [`monitoring/`](monitoring/) folder runs Prometheus and Grafana, pinned official images, already set up for these metrics: a dashboard, alert rules and the scrape configuration. It needs a Linux host with Docker and Docker Compose 2.23.1 or later that can reach NetBox, and a read-only API token of a user made for this, with view permission on Percepxion sources, devices, device links, cable drift, Percepxion drift and SLC checks and nothing else. Turn the change watch on for your sources first; it's what the metrics come from.

```sh
cd monitoring
cp env.example .env                  # set NETBOX_HOST, and NETBOX_TOKEN_TYPE to Token for a v1 token
mkdir -m 700 secrets
printf '%s' '<NetBox API token>' > secrets/netbox_token
printf '%s' '<a Grafana admin password>' > secrets/grafana_admin_password
chmod 644 secrets/*
docker compose up -d
```

Open Grafana at `http://127.0.0.1:3000` and sign in as `admin`; the **Lantronix console servers** dashboard is the home page. Your console servers show within two minutes of the first scrape. The dashboard has fleet counts, a table of console servers (connection, firmware and whether it's on target, temperature, power supplies, last contact, direct check), ports needing attention, attached devices, open cable drift and Percepxion drift, direct checks, and trends.

| Alert | Fires when |
|---|---|
| `OOBConsoleServerOffline` (critical) | A console server isn't Connected to Percepxion for 5 minutes |
| `OOBManagedDeviceLost` | A port that was Managed in the last 30 minutes no longer is |
| `OOBPortNeedsAttention` | A port stays in Error or Quarantine for 10 minutes |
| `OOBPowerSupplyFault` | A power supply doesn't report Ok for 10 minutes |
| `OOBCableDrift` | Cable drift stays open for 10 minutes |
| `OOBPercepxionDrift` | Percepxion drift opens |
| `OOBSlcCheckFailing` | A direct SLC check hasn't read its SLC for an hour |
| `OOBPercepxionLoginFailing` | The plugin's Percepxion login was refused in the last 30 minutes |
| `OOBMetricsStale` | The change watch's data is out of date for 10 minutes |
| `OOBMetricsScrapeFailing` | Prometheus can't read the metrics URL for 5 minutes |
| `OOBFirmwareOffTarget` (info) | A console server isn't on its `firmware_targets` version for an hour |

Each alert carries `severity` and an `oob_alert` key for routing. Prometheus evaluates them and shows them under **Alerts**; to send them anywhere, uncomment the `alerting` block in `compose.yaml` and point it at your Alertmanager. If you already run Prometheus and Grafana, take `prometheus/alerts.yml` and `grafana/dashboards/lantronix-console-servers.json` and the scrape job from `compose.yaml`; the dashboard expects a Prometheus data source with uid `lantronix-prometheus`.

Both web UIs listen on 127.0.0.1 only until you change `GRAFANA_BIND` or `PROMETHEUS_BIND`. To share Grafana, put an HTTPS proxy in front of it. Keep Prometheus on 127.0.0.1: it has no login. The token and password are read from files in `secrets/`, never from `.env` or the container settings. Grafana runs read-only with sign-up, anonymous access, usage reporting and update checks off; both containers drop every capability.

## Permissions

| Permission | Allows |
|---|---|
| `netbox_lantronix.add/change/delete_percepxionsource` | manage sources |
| `netbox_lantronix.sync_percepxionsource` | run **Sync now** or the sync API call, and schedule syncs when saving a source |
| `netbox_lantronix.view_*` | see sources, links, rules, overrides, findings and run history |
| `netbox_lantronix.approve_devicelink` | approve pending device adoptions, together with `dcim.change_device` on the device being adopted |
| `netbox_lantronix.add/change_modelrule`, `..._devicetypeoverride` | resolve ambiguous models |
| `netbox_lantronix.add/change/delete_slccheck` | add or remove a direct SLC check, turn it on or off; changes are in the change log |
| `netbox_lantronix.pin_slccheck` | set or move a check's certificate pin, which decides where the SLC login may go. Grant it only to people you'd trust with that login |

The sync user needs `dcim.view/add/change_device` and `dcim.view/change_consoleserverport`, plus view on device types, sites, roles and platforms. Constrain these with NetBox object permissions, for example to one site, and the plugin stays inside them. A run that would write a device or port outside them fails as a whole, with the reason on the job, and changes no device or port. The plugin's own records (device links, port facts and findings) aren't covered by those permissions. A device that NetBox's own validation rejects is skipped with a "conflict" finding, and the rest of the run goes on.

The **Open console** button and the facts panel are shown only to users who can view the device and its ports. Device links, SLC checks, cable drift and Percepxion drift are listed only for devices the user can view. Findings aren't tied to a NetBox device, so anyone with view permission on findings sees every finding for the source, including device names; grant it accordingly.

A serial match inside the source's site adopts the device without approval, so permission to change a source's site is permission to adopt devices in that site. A schedule set by a user keeps running if that user later loses the sync permission; disable the source or set its interval to 0 to stop it.

Each sync logs in to Percepxion, reads, then revokes its refresh token and closes the connection. Percepxion keeps the access token it issued valid until that token expires, which the plugin can't shorten.

## Open console

The button opens `ssh://<address>:<SSH port>` with your SSH client, and you sign in to the console server as yourself. Hover over the button to see the address and port it opens.

The button is in three places:

- **The device you want to reach.** Any device whose console port is cabled in NetBox to a synced console server port gets **Open console** on its own page, so you don't need to know which console server port it's on. The tooltip names the console server and port. With several console ports cabled, each gets a button labelled with its port name.
- **The console server port**, as before.
- **The console server.** Its Percepxion panel lists the ports in use (cabled in NetBox, or with a device attached according to Percepxion), each with its button.

A user sees a button only for a cable, console server port and device link they may view.

**Address.** The device's primary IP in NetBox, or the management address the console server reports to Percepxion when no primary IP is set. The button isn't shown for loopback, link-local, multicast or unspecified addresses. Set a primary IP in NetBox when you want NetBox, not Percepxion, to decide where the link goes.

**SSH port.** Each sync reads every port's SSH port and whether SSH to the port is on from the console server's configuration in Percepxion (the Device Ports settings: **Starting SSH Port**, or `set deviceport port <n> sshport <tcp port>` for one port). When someone changes them on the console server, the button follows after the console server next uploads its configuration and the plugin next syncs. The device link shows where a unit's ports come from under **Console SSH ports**.

- A port with SSH turned off on the console server gets no button.
- A unit whose configuration Percepxion doesn't hold, or can't return, keeps the ports from the last sync that read them. A unit never read uses the source's **SSH base port** plus the port number, which is the factory numbering (3001 for port 1).

On the console server, direct SSH access is off by default on every port. Turn it on for the ports you want to reach, for example `set deviceport port 1-48 sshin enable` (answer `yes` to the confirmation), or from the WebUI's device port settings with **Apply Settings** to the ports you choose.

### What the configuration read involves

Percepxion's port search doesn't report a port's SSH port, so the plugin reads it from the unit's stored configuration, one request per console server per sync (`POST /v1/telemetry/config/edit`; despite the name it changes nothing, and the request that saves a configuration isn't on the plugin's list of allowed requests).

That response is the unit's whole settings tree. Percepxion masks its password fields, but SNMP community strings and similar detail are in it. The plugin reads two settings per port, the SSH port and whether SSH is on, and drops the rest before anything else sees it: nothing else is stored, logged or put in a finding or error. The account needs no extra rights for this; it can already read the configuration.

To turn the read off, set `"read_port_config": False` on the endpoint. Every button on that endpoint then uses the source's SSH base port plus the port number.

## Console coverage gate

The plugin includes a NetBox script that reports, for the devices you choose, which ones have a ready console path: a console cable in NetBox to a port on a synced SLC, with that port in a ready state (Managed or Identified by default). Those states come from serial discovery, which needs SLC 9000 firmware 9.8.0.0 or later. Run it before a change, and stop the change when any device has no way back.

The `oob_coverage_gate` role in the [lantronix.oob](https://github.com/Lantronix/ansible-collection-oob) Ansible collection runs this script by name (`ConsoleCoverageGate`) and fails the play when a device isn't covered.

To install it, upload [`netbox_lantronix/coverage/console_coverage_gate.py`](netbox_lantronix/coverage/console_coverage_gate.py) under **Customization > Scripts > Add**. You can also sync it from a data source or copy it into `SCRIPTS_ROOT`. The file is a thin wrapper: the gate logic is in the installed plugin, so it updates when you upgrade the plugin.

The gate needs the console cables in NetBox: each device's console port cabled to the SLC console server port that reaches it. The plugin doesn't create those cables. The script is read only and reports only what the requesting user may view; a cable whose SLC end the user can't see is reported as `peer_not_visible`, with no SLC details.

To run it through the REST API, as the Ansible role does, the token's user needs `view` and `run` on the script. NetBox 4.7.4 and later return a script's result only to a user who can view its job, so that user also needs `view` on **Core > Job**; the constraint `{"user__username": "<that user>"}` limits it to its own jobs.

Each device in the report gets a reason when it isn't covered: `no_console_port`, `no_console_cable`, `peer_not_visible`, `peer_not_console_server`, `slc_not_synced`, `port_name_unparsed`, `no_slc_host`, `port_state_unknown`, `port_state_not_ready` or `ssh_disabled` (SSH to that console server port is turned off on the unit). The report's `ssh_port` is the port's own SSH port when a sync has read it. The script returns the full report as JSON (schema `aoob.console-coverage/v1`).

## Troubleshooting

| Symptom | Check |
|---|---|
| Plugin doesn't load | NetBox log names the endpoint and missing key, or a NetBox version outside 4.6 to 4.7 |
| Job stays queued | RQ worker not running |
| Job shows **Failed** and you need the reason | The **Error** row under the source's last sync, the job's **Log** tab, or the `netbox_lantronix.sync` line in the worker log (`docker compose logs netbox-worker`) |
| Job shows **Errored** with "The worker stopped during this run" | The NetBox worker or its host restarted during the run. The schedule goes on by itself; click **Sync now** to sync at once. If the user who last saved the source may no longer sync it, the schedule stops: save the source again as a user with the `sync_percepxionsource` permission. |
| Job fails with "isn't configured to sync this source's organization" | The source's organization ID isn't in the endpoint's `organizations` list |
| Job fails with "not authorized (HTTP 403)" | The Percepxion account can log in but lacks access to that call. Check its role in the organization. This doesn't pause scheduled runs. |
| Job fails with "was redirected" | The endpoint `url` answers with a redirect. Use the final address. |
| Job fails with a login error | Credentials in the environment. After a rejected login, scheduled runs pause for at least 30 minutes. Fix the credentials, restart NetBox, then click **Sync now**; it retries at once only when the credentials changed. |
| Job fails with a permission error | The sync user's object permissions don't cover the device or site named in the error |
| Port states stay empty or cables don't change for a console server, and the job log says Percepxion has no port telemetry for it | Telemetry is off for that device, which is how Percepxion registers a new one. In Percepxion, open the device's **Telemetry** tab and turn on its port items. |
| Device missing after a sync | **Findings**: ambiguous model, missing device type, name conflict or pending adoption |
| PuTTY or ssh reports "connection refused" | Direct SSH access is off on that port of the console server (see [Open console](#open-console)) |

## Support

- Bugs and feature requests: [GitHub Issues](https://github.com/Lantronix/netbox-lantronix/issues). Include the plugin and NetBox versions, and the findings or job log from the sync.
- Questions about Percepxion or Lantronix console servers: [Lantronix Technical Support](https://www.lantronix.com/technical-support/).

## License

Apache-2.0
