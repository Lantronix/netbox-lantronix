# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Add each user-visible change under **Unreleased** as it merges, under the heading that sets the next version: **Breaking** (a change users must act on) for a major, **Added** or **Removed** for a minor, **Changed**, **Fixed**, **Deprecated** or **Security** for a patch. Dependabot updates are listed at release time. Each release is a `vX.Y.Z` tag with a GitHub Release built from its section below.

## [Unreleased]

## [0.12.0] - 2027-01-02

### Added

- **Exact SLC 9000 and SLC 8000 models without model rules**: when a unit's model fits several device types, a full sync has Percepxion run `show sysconfig` on it and creates the device with its exact type in the same run. The ambiguous-model finding now says what it's waiting for. It's the only command the plugin can start, it changes nothing on the unit, and each unit is asked at most once a day. On by default; turn it off with the new `identify_models` setting on the endpoint.
- **SLC 8000 device types**: SLC 8000 units, which needed a device override each, now get their exact type from `show sysconfig` the way SLC 9000 units do, so the next full sync creates the connected ones. Model rules accept SLC 8000 types. Nothing on the unit says it's the TAA version: the `taa_models` endpoint setting picks those types.
- **Monitoring package** (`monitoring/`): Prometheus and Grafana in one compose file with pinned official images, a Lantronix console servers dashboard, 11 alert rules with tests, and the scrape configuration for the plugin's metrics. Set the host and a token, start it, and your console servers show within two minutes. Grafana and Prometheus listen on 127.0.0.1 by default and read the token and password from files.
- **Direct SLC check** (Lantronix > SLC checks): for console servers you choose, the change watch reads the port list from the SLC itself and compares it with Percepxion's. A difference seen on two checks in a row opens a record under Lantronix > Percepxion drift, posts to chat, and shows in the new `lantronix_percepxion_drift`, `lantronix_slc_check_up` and `lantronix_slc_check_last_success_timestamp_seconds` metrics. Off by default. Each check pins the SLC's certificate, signs in once with the login in the new `slc_login` setting (with the required list of the only networks it may connect to); setting a certificate pin needs the new `pin_slccheck` permission, signs out, and warns when that login has more rights than reading ports needs. Adds a database migration.
- **Chat**: syncs post console port changes (device attached, changed, removed) and cable drift opening or resolving to Slack or Microsoft Teams incoming webhooks, set with the new `chat_webhooks` setting. Device-reported values are escaped, a run posts at most 20 messages, and a failed post is retried once and never fails the sync.
- **Metrics**, `GET /api/plugins/lantronix/metrics/`: Prometheus metrics for your console servers and ports (state, attached device, health, firmware) and open cable drift, served from what the change watch last read, with stable metric names for dashboards and alert rules. Needs a NetBox token whose user may view Percepxion sources, and reports only the devices that user may view. The change watch now also makes one device search per check. New optional setting `firmware_targets`.
- **Cable drift** (Lantronix > Cable drift): each sync records the console server ports where NetBox's console cable and the console server's report disagree (cabled but Disconnected, device reported but no cable, cabled to a different device), with what each side says, when it started and, once resolved, how long it lasted. Works with cable management on or off. Adds a database migration.

### Changed

- The change watch reads every console server's ports with one Percepxion port search, up to 1,000 ports a request, instead of one telemetry read per console server: a few requests per check for any fleet size. Measured on a lab SLC, a moved console cable shows in port search within 20 seconds of the per-server read. The first check after upgrading is a new baseline and syncs nothing. Full syncs also read ports 1,000 a page instead of 50.

### Fixed

- **Findings** lists each source's last full run, so a finding shows once and leaves the list when it's settled. Add `?job=<id>` for an earlier run.
- An EMG 8500 with a Wi-Fi module got the APAC LTE device type, or none. Wi-Fi, dial-up and Ethernet switch modules are add-ons and no longer change the type, modules in either bay give the same type, and an EMG 7500 with Wi-Fi and LTE gets its own. An EMG 7500 that doesn't detect its built-in cellular modem got no type and now gets its cellular one. Devices created earlier keep their type: check any EMG 8500 whose type ends in 20S.
- A `show sysconfig` job that ran on several units is used for the units that finished, even while another unit in the same job hasn't.

## [0.11.1] - 2027-01-01

### Fixed

- A sync or change watch cut off by a host restart stayed **Running** in NetBox for good. Its schedule stopped, and after an interrupted sync every later sync of that source failed with "Another sync for this source is running". NetBox now marks such a run as **Errored** and goes on with the schedule, within about 10 minutes of the workers noticing it. A new system job, **Percepxion interrupted run check**, does this; **Sync now** and saving the source do it at once. A schedule goes on only if the user who set it may still sync the source.
- When a user without the sync permission saved a source while its sync or change watch was running, the schedule went on. That run is now the last one.

## [0.11.0] - 2027-01-01

### Added

- **Remove cable after no signal for** on a Percepxion source sets how long **Manage console cables** keeps a cable after its port loses signal: `0`, `never`, or days, hours and minutes such as `2d`, `4h`, `15m` or `1d 6h`. A device that is powered off looks the same to the console server as a cable that was pulled, so a wait keeps cables through maintenance and power cuts. The default, `0`, removes the cable at the next sync, as before. While a cable is kept, a **Cabled, no signal** finding gives the port and the time. Run the database migration when you upgrade.

### Fixed

- The job log now warns when Percepxion has no port telemetry for a console server. Telemetry is off for a newly registered device, and the sync left its port states and cables unchanged without saying why.
- A port the console server can't identify, which is normal for servers and PDUs, alternates between `Identifying` and `Unidentified` for as long as it stays cabled. Both are now stored as `Unidentified`, so it no longer fills the change log or makes the change watch sync the console server over and over.
- A device matched on hostname only that moves to a free port is updated in one sync instead of two, when its serial number in NetBox doesn't contradict the one it reports.

## [0.10.2] - 2026-12-19

### Fixed

- On NetBox 4.7, a sync that changed something failed with `'NetBoxFakeRequest' object has no attribute 'path_info'`, and its changes were lost, when a webhook or script event rule acted on an object the sync changed.

## [0.10.1] - 2026-12-18

### Security

- Endpoint settings, the Percepxion password included, can no longer be reached from export templates, config templates, custom links or webhook templates. Before, anyone allowed to write one of those templates could print the endpoint's username and password through a Percepxion source or a linked device.

### Changed
- Dependency updates (Dependabot): actions/setup-node 7.2.0 (the) (#45).

## [0.10.0] - 2026-11-24

### Added

- **Events URL** for each source, `POST /api/plugins/lantronix/sources/<id>/events/`, turned on by the new endpoint setting `webhook_secrets`. A signed Percepxion event (webhook-payload v1) for a port attach, port state or device status change syncs that console server within seconds. No NetBox token; the HMAC signature is the authentication.
- **Focused sync**: events, the change watch and the sync API with `device_ids` sync only the console servers that changed, reading and writing only their ports and cables. Requests made while one waits to start join it.
- **Change watch interval**, a per-source setting (off by default): checks each linked console server's port state on that interval and syncs the ones whose ports changed. For sites where nothing can reach NetBox. Run `manage.py migrate` after upgrading.
- The sync API takes `{"device_ids": [...]}` for a focused sync, accepted even while another sync runs.

## [0.9.0] - 2026-11-18

### Added

- **Manage console cables**, a per-source setting (off by default). Each sync creates and deletes console cables on the source's console server ports to match what the console server reports: a cable goes only when the port is Disconnected, and a cable is created only when the attached device matches exactly one NetBox device by serial or hostname. Created cables are tagged `lantronix-discovered`, and each change writes a journal entry on the attached device. The sync user needs `dcim.view/add/delete_cable`. Run `manage.py migrate` after upgrading. See **Console cables** in the README.

## [0.8.0] - 2026-11-15

### Added

- **Open console** on the page of the device you want to reach: any device whose console port is cabled in NetBox to a synced console server port gets the button, without a visit to the console server port. The console server's own page now lists its ports in use, each with its button.
- The console coverage gate reports each port's own SSH port, and a device whose console server port has SSH turned off is not covered (reason `ssh_disabled`).
- The **Open console** button now uses each port's real SSH port, read from the console server's configuration in Percepxion on every sync, so it follows a change to **Starting SSH Port** or to one port's `sshport`. A port with SSH turned off gets no button. Before, the port was always the source's SSH base port plus the port number, which is wrong on a unit whose ports were renumbered. Units Percepxion holds no configuration for keep using the base port.
- Endpoint setting `read_port_config` (on by default) turns that read off. The read returns the unit's whole configuration; the plugin keeps two settings per port and drops the rest. See **Open console** in the README. Run `manage.py migrate` after upgrading.

### Changed
- Dependency updates (Dependabot): actions/setup-python 7.1.0 (the) (#36).

## [0.7.0] - 2026-11-11

### Added

- **Console coverage gate**, a NetBox script that reports which devices have a ready console path through a synced SLC port, with a reason for each device that doesn't. Upload `netbox_lantronix/coverage/console_coverage_gate.py` under **Customization > Scripts**; the lantronix.oob `oob_coverage_gate` role runs it before a change.

## [0.6.2] - 2026-11-11

### Changed

- A "no device type" finding now offers **Set type for this device**, the way an "ambiguous model" finding does. This is the one-click path for SLC 8000 units, which need a device override.

## [0.6.1] - 2026-11-11

### Security

- Device links are listed, shown and deleted only for devices the user can view. Before, view permission on device links showed the name, management address and firmware of every linked console server.
- Approving a pending adoption now also needs change permission on the device being adopted.
- A pending adoption is no longer recorded for a device the sync user can't change, and port facts and link details are no longer written for one. Before, these records ignored the sync user's object permissions.
- The **Open console** button isn't shown for a loopback, link-local, multicast or unspecified address, and its tooltip shows the address and port it opens.
- Each sync now revokes its Percepxion refresh token and closes the connection when it has finished reading.
- Conflict findings no longer name the manufacturer or platform of another NetBox device.
- Zero-width and other invisible characters are removed from labels, descriptions and attached-device details read from Percepxion.

### Fixed

- Stored `show sysconfig` output that can't be read no longer stops the sync. The device type falls back to the model rules.
- A mistyped `web_port_url` no longer breaks console port pages; the **Open in Percepxion** button is left out.
- The SSH base port must be between 1 and 65000, so the port a console link opens is always valid.
- The manufacturer, platform and custom field the plugin creates on its first run are now part of the sync's transaction and change log.

## [0.6.0] - 2026-11-11

### Security

- The Percepxion client no longer follows HTTP redirects. A redirect from the endpoint could carry the session token, and on a 307 or 308 the login request, to another host. A redirect now fails the sync with "was redirected".
- Devices outside a source's organization are no longer named in findings, and the plugin no longer asks Percepxion for their port state. A sync records one "out of organization" finding with a count.
- The endpoint setting `verify` must be `True` or `False`. Values such as `None`, `0` or an empty string turned certificate checking off without showing the warning; they now stop the plugin at startup with an error that names the endpoint.

### Added

- Endpoint setting `organizations`: the list of Percepxion organization IDs that sources on the endpoint may sync. Set it when the Percepxion account can see more than one organization. Without it, anyone who can add or edit a source can sync any organization the account can see.

### Fixed

- A refused Percepxion call no longer counts as a rejected login. Before, any HTTP 401 or 403, even for one device, paused the source for at least 30 minutes and blocked **Sync now**. Now only a rejected login does that. A session that ends mid-sync logs in again once, and a device whose port state is refused is skipped.
- A device that NetBox validation rejects no longer fails every sync. It is skipped with a "conflict" finding that gives NetBox's reason, and the other devices sync.
- A Percepxion device whose name differs only by letter case from a NetBox device is now matched to it. Before, the sync tried to create a second device, NetBox refused it, and every run failed.
- The README no longer implies SLC 8000 units get a device type automatically. They need a device override.

## [0.5.4] - 2026-11-10

### Fixed

- A sync with a Percepxion **project_admin** account no longer fails with `POST /v1/job/jobgroup/search returned HTTP 400`. The `show sysconfig` lookups now send the source's organization ID, which Percepxion requires from project_admin sessions.
- A failed or errored sync now writes the source, job number and reason to the NetBox worker log (`docker logs`), not only to the job's own log, so the cause shows up without opening the job.

## [0.5.3] - 2026-11-10

### Fixed
- The plugin's Author field in NetBox's plugin list now shows Lantronix instead of a dash.
- The README's first sync steps now give the real menu path, the Lantronix menu in the sidebar, instead of a Plugins menu that doesn't exist.

## [0.5.2] - 2026-11-10

### Fixed
- The attached device panel on a console server port no longer shows a dash in front of the model or OS version when Percepxion reports no make or OS name.

## [0.5.1] - 2026-11-10

### Changed
- Published on PyPI. Install with `pip install netbox-lantronix`.

## [0.5.0] - 2026-11-10

### Added
- REST endpoint to start a sync: `POST /api/plugins/lantronix/sources/<id>/sync/` queues a run, as the Sync now button does. It answers 202 with the job, 403 without the sync permission, and 409 when the source is disabled or a run is already queued or running. Webhook receivers can call it when Percepxion reports a port or device change, so NetBox updates without waiting for the schedule.

## [0.4.0] - 2026-11-09

### Added
- Device links record the running firmware Percepxion reports, shown on the link and device pages and in the API.

## [0.3.0] - 2026-11-09

### Added
- NetBox 4.7 support.

### Changed
- Requires NetBox 4.6 or later. The plugin's migrations depend on NetBox 4.6, so it never installed on 4.5 even though it allowed 4.5.

## [0.2.1] - 2026-11-09

### Fixed
- NetBox's Plugins page (`/core/plugins/`) and other views that list installed plugins no longer fail with `module 'netbox_lantronix.config' has no attribute 'version'`. The endpoint checks module was named `config`, and loading it replaced the plugin's `config` attribute.

## [0.2.0] - 2026-11-06

### Added
- A Docker quick start in `docker/` that builds a NetBox 4.6 image with the plugin from this repository.
- SLC and EMG device type definitions in `docker/device-types`, with a setup script that imports them and creates the sync user.

### Fixed
- The install steps now use a release archive, and the README's device type steps point to definitions in this repository.

## [0.1.1] - 2026-11-05

### Fixed
- A port whose status is Disconnected now reports nothing attached, even while the SLC still keeps the managed device record, so pulling a console cable shows up as a detach.

## [0.1.0] - 2026-10-31

### Added
- First release. NetBox plugin that keeps NetBox current with the Lantronix SLC 9000, SLC 8000 and EMG console servers managed by Percepxion: devices, console server ports, port labels and attached-device facts.

[Unreleased]: https://github.com/Lantronix/netbox-lantronix/compare/v0.12.0...HEAD
[0.12.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.10.2...v0.11.0
[0.10.2]: https://github.com/Lantronix/netbox-lantronix/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/Lantronix/netbox-lantronix/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.5.4...v0.6.0
[0.5.4]: https://github.com/Lantronix/netbox-lantronix/compare/v0.5.3...v0.5.4
[0.5.3]: https://github.com/Lantronix/netbox-lantronix/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/Lantronix/netbox-lantronix/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Lantronix/netbox-lantronix/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/Lantronix/netbox-lantronix/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Lantronix/netbox-lantronix/releases/tag/v0.1.0
