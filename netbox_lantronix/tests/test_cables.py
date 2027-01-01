"""Console cable management against a real NetBox database."""

from datetime import timedelta

from dcim.models import (
    Cable,
    ConsolePort,
    ConsoleServerPort,
    Device,
    DeviceRole,
    DeviceType,
    Manufacturer,
)
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from extras.models import JournalEntry

from ..models import CableDrift, DeviceLink
from ..sync.apply import CABLE_TAG, apply_plan, build_context, build_snapshot
from ..sync.planner import plan
from .netbox_fixtures import TYPE_SLUG, make_world, px_device, px_port

MANAGED = {
    "make": "Cisco",
    "model": "WS-C3560CG-8TC-S",
    "serial": "FOC1234X0AB",
    "os": "IOS",
    "os_version": "15.2(2)E10",
    "state": "Managed",
    "attached": "yes",
}


def gone(state="Disconnected"):
    return {"state": state, "attached": "no"}


class _CableWorld(TestCase):
    def setUp(self):
        self.w = make_world()
        self.source = self.w["source"]
        self.run_sync([px_port(1), px_port(2), px_port(3)])  # creates SLC-A and its ports
        self.slc = Device.objects.get(name="SLC-A")
        cisco_mfr = Manufacturer.objects.create(name="Cisco", slug="cisco")
        other = DeviceType.objects.create(manufacturer=cisco_mfr, model="Generic", slug="generic")
        role = DeviceRole.objects.create(name="Switch", slug="switch")
        self.cisco = self._device("edge-switch-01", "FOC1234X0AB", other, role)
        self.emg = self._device("emg-01", "0080A3EMG", other, role)
        self.firewall = self._device("firewall-01", "", other, role)

    def _device(self, name, serial, dtype: DeviceType, role):
        d = Device.objects.create(
            name=name, serial=serial, device_type=dtype, role=role, site=self.w["site"]
        )
        ConsolePort.objects.create(device=d, name="Console")
        return d

    def port(self, n):
        return ConsoleServerPort.objects.get(device=self.slc, name=f"Port-{n:02d}")

    def cable(self, n, device):
        Cable(
            a_terminations=[self.port(n)],
            b_terminations=[device.consoleports.get()],
            status="connected",
        ).save()

    def peer(self, n):
        p = self.port(n)
        if not p.cable_id:
            return None
        (far,) = p.link_peers
        return far.device.name

    def run_sync(self, ports):
        devices = [px_device()]
        ctx = build_context(self.source)
        ctx = type(ctx)(**{**ctx.__dict__, "rules": {("SLC9032", 32, 0): TYPE_SLUG}})
        nb_devices, nb_ports = build_snapshot(self.source, devices)
        p = plan(ctx, devices, ports, nb_devices, nb_ports)
        p.observed = [x for x in ports if "attached" in x.facts]  # what the job does
        return p, apply_plan(p, self.source, self.w["user"])

    def recabled(self):
        """Cisco moved from Port-01 to Port-03; the EMG on Port-02 isn't identified yet."""
        return [
            px_port(1, **gone()),
            px_port(2, **gone("Unidentified")),
            px_port(3, hostname="edge-switch-01", **MANAGED),
        ]


class CableTest(_CableWorld):
    def test_recabling_moves_the_cisco_and_keeps_the_unidentified_emg(self):
        self.cable(1, self.cisco)
        self.cable(2, self.emg)
        self.cable(3, self.firewall)
        self.source.manage_cables = True
        self.source.save()
        p, counts = self.run_sync(self.recabled())
        self.assertEqual(counts["cables"]["created"], 1)
        self.assertEqual(counts["cables"]["deleted"], 2)  # Port-01 moved, Port-03 replaced
        self.assertEqual(
            [self.peer(1), self.peer(2), self.peer(3)], [None, "emg-01", "edge-switch-01"]
        )
        new = self.port(3).cable
        self.assertEqual(list(new.tags.values_list("slug", flat=True)), [CABLE_TAG])
        notes = JournalEntry.objects.filter(assigned_object_id=self.cisco.pk)
        self.assertTrue(any("created" in j.comments for j in notes))
        self.assertTrue(
            JournalEntry.objects.filter(
                assigned_object_id=self.firewall.pk, comments__contains="removed"
            ).exists()
        )

    def test_second_run_changes_nothing(self):
        self.source.manage_cables = True
        self.source.save()
        self.run_sync(self.recabled())
        _, counts = self.run_sync(self.recabled())
        self.assertEqual((counts["cables"]["created"], counts["cables"]["deleted"]), (0, 0))

    def test_off_by_default_writes_no_cables(self):
        self.cable(1, self.cisco)
        _, counts = self.run_sync(self.recabled())
        self.assertNotIn("cables", counts)
        self.assertEqual(self.peer(1), "edge-switch-01")
        self.assertIsNone(self.peer(3))

    def test_ports_without_telemetry_state_are_left_alone(self):
        self.cable(1, self.cisco)
        self.source.manage_cables = True
        self.source.save()
        _, counts = self.run_sync([px_port(1, state="Disconnected"), px_port(2), px_port(3)])
        self.assertEqual(self.peer(1), "edge-switch-01")
        self.assertEqual(counts["cables"]["deleted"], 0)

    def test_unknown_attached_device_is_a_finding(self):
        self.source.manage_cables = True
        self.source.save()
        ports = [px_port(3, hostname="nobody", **{**MANAGED, "serial": "NOPE"})]
        p, counts = self.run_sync(ports)
        self.assertEqual(counts["cables"]["created"], 0)
        self.assertIn("attached_unmatched", [f.kind for f in p.findings])

    def test_same_serial_in_another_site_is_out_of_scope(self):
        self.cisco.site = self.w["other_site"]
        self.cisco.save()
        self.source.manage_cables = True
        self.source.save()
        p, counts = self.run_sync(self.recabled())
        self.assertEqual(counts["cables"]["created"], 0)
        self.assertIsNone(self.peer(3))
        self.assertIn("attached_unmatched", [f.kind for f in p.findings])

    def wait(self, text):
        self.source.manage_cables = True
        self.source.cable_no_signal_after = text
        self.source.full_clean()
        self.source.save()

    def clock(self):
        return DeviceLink.objects.get(device=self.slc).no_signal

    def rewind(self, **ago):
        """Pretend the no-signal times were stored this long ago, and the cables before that."""
        link = DeviceLink.objects.get(device=self.slc)
        times = {k: (timezone.now() - timedelta(**ago)).isoformat() for k in link.no_signal}
        DeviceLink.objects.filter(pk=link.pk).update(no_signal=times)
        Cable.objects.update(created=timezone.now() - timedelta(days=30))

    def on(self):
        return [px_port(1), px_port(2), px_port(3, hostname="edge-switch-01", **MANAGED)]

    def off(self):
        return [px_port(1), px_port(2), px_port(3, **gone())]

    def test_zero_removes_the_cable_at_the_next_sync(self):
        self.assertEqual(self.source.cable_no_signal_after, "0")
        self.wait("0")
        self.run_sync(self.on())
        _, counts = self.run_sync(self.off())
        self.assertEqual(counts["cables"]["deleted"], 1)
        self.assertIsNone(self.peer(3))
        self.assertEqual(self.clock(), {})

    def test_a_wait_keeps_the_cable_until_the_time_is_up(self):
        self.wait("2d")
        self.run_sync(self.on())
        cable_id = self.port(3).cable_id
        p, counts = self.run_sync(self.off())
        self.assertEqual((counts["cables"]["deleted"], self.port(3).cable_id), (0, cable_id))
        self.assertIn("cabled_no_signal", [f.kind for f in p.findings])
        first = self.clock()
        self.assertEqual(list(first), [str(self.port(3).pk)])
        self.run_sync(self.off())
        self.assertEqual(self.clock(), first)  # the clock isn't restarted by a later sync
        self.rewind(hours=47)
        _, counts = self.run_sync(self.off())
        self.assertEqual(counts["cables"]["deleted"], 0)
        self.rewind(hours=49)
        _, counts = self.run_sync(self.off())
        self.assertEqual(counts["cables"]["deleted"], 1)
        self.assertIsNone(self.peer(3))
        self.assertEqual(self.clock(), {})
        notes = JournalEntry.objects.filter(assigned_object_id=self.cisco.pk)
        self.assertTrue(any("no signal since" in j.comments for j in notes))

    def test_powering_back_on_keeps_the_cable_and_clears_the_clock(self):
        self.wait("2d")
        self.run_sync(self.on())
        cable_id = self.port(3).cable_id
        self.run_sync(self.off())
        self.run_sync(self.on())
        self.assertEqual((self.port(3).cable_id, self.clock()), (cable_id, {}))

    def test_a_cable_drawn_after_the_signal_went_gets_a_full_wait(self):
        self.wait("2d")
        self.run_sync(self.on())
        self.run_sync(self.off())
        self.rewind(days=9)
        self.port(3).cable.delete()
        self.cable(3, self.firewall)
        _, counts = self.run_sync(self.off())
        self.assertEqual((counts["cables"]["deleted"], self.peer(3)), (0, "firewall-01"))

    def test_a_move_updates_both_ports_at_once_whatever_the_wait(self):
        self.wait("never")
        self.run_sync(self.on())
        moved = [px_port(1, hostname="edge-switch-01", **MANAGED), px_port(2), px_port(3, **gone())]
        _, counts = self.run_sync(moved)
        self.assertEqual((counts["cables"]["created"], counts["cables"]["deleted"]), (1, 1))
        self.assertEqual((self.peer(1), self.peer(3)), ("edge-switch-01", None))

    def test_ports_not_read_this_run_keep_their_clock(self):
        self.wait("2d")
        self.run_sync(self.on())
        self.run_sync(self.off())
        first = self.clock()
        self.run_sync([px_port(1), px_port(2), px_port(3, state="Disconnected")])
        self.assertEqual(self.clock(), first)

    def test_the_setting_is_checked_and_stored_in_lower_case(self):
        self.source.cable_no_signal_after = " 1D 6H "
        self.source.full_clean()
        self.assertEqual(self.source.cable_no_signal_after, "1d 6h")
        for bad in ("15", "soon", ""):
            self.source.cable_no_signal_after = bad
            with self.assertRaises(ValidationError) as caught:
                self.source.full_clean()
            self.assertIn("cable_no_signal_after", caught.exception.message_dict)


class CableDriftTest(_CableWorld):
    """Drift records: what NetBox records against what the SLC reports, per port."""

    def open_drift(self):
        return {
            (r.port.name, r.kind, r.recorded, r.reported)
            for r in CableDrift.objects.filter(closed__isnull=True)
        }

    def test_drift_is_recorded_while_cables_are_unmanaged(self):
        self.cable(1, self.cisco)
        _, counts = self.run_sync(self.recabled())
        assert self.open_drift() == {
            ("Port-01", "disconnected", "edge-switch-01 Console", "Disconnected"),
            ("Port-03", "not_recorded", "No cable", "edge-switch-01"),
        }
        assert counts["drift"] == {"opened": 2, "closed": 0, "open": 2}
        assert self.peer(1) == "edge-switch-01"  # nothing written

    def test_a_second_run_keeps_one_record_per_port(self):
        self.cable(1, self.cisco)
        self.run_sync(self.recabled())
        first = {r.pk: r.opened for r in CableDrift.objects.all()}
        _, counts = self.run_sync(self.recabled())
        assert counts["drift"] == {"opened": 0, "closed": 0, "open": 2}
        assert {r.pk: r.opened for r in CableDrift.objects.all()} == first
        assert all(r.last_seen >= r.opened for r in CableDrift.objects.all())

    def test_fixing_the_cable_closes_the_record_with_its_duration(self):
        self.cable(1, self.cisco)
        self.run_sync(self.recabled())
        Cable.objects.filter(terminations__termination_id=self.port(1).pk).delete()
        self.cable(3, self.cisco)
        _, counts = self.run_sync(self.recabled())
        assert counts["drift"] == {"opened": 0, "closed": 2, "open": 0}
        closed = CableDrift.objects.get(port=self.port(1))
        assert closed.closed is not None and closed.duration >= timezone.timedelta(0)
        assert not self.open_drift()

    def test_managed_cables_leave_no_drift_behind(self):
        self.source.manage_cables = True
        self.source.save()
        self.cable(1, self.cisco)
        _, counts = self.run_sync(self.recabled())
        assert self.peer(3) == "edge-switch-01"
        assert counts["drift"]["opened"] == 0 and not self.open_drift()

    def test_unobserved_ports_keep_their_open_record(self):
        self.cable(1, self.cisco)
        self.run_sync(self.recabled())
        # Port-01 has no telemetry state this run: its SLC report can't be judged.
        _, counts = self.run_sync(
            [
                px_port(1),
                px_port(2, **gone("Unidentified")),
                px_port(3, hostname="edge-switch-01", **MANAGED),
            ]
        )
        assert (
            "Port-01",
            "disconnected",
            "edge-switch-01 Console",
            "Disconnected",
        ) in self.open_drift()
        assert counts["drift"]["closed"] == 0

    def test_a_different_device_replaces_the_record(self):
        self.cable(1, self.cisco)
        self.run_sync(self.recabled())  # Port-01 disconnected
        _, counts = self.run_sync(
            [px_port(1, hostname="emg-01", **{**MANAGED, "serial": "0080A3EMG"})]
        )
        assert (
            "Port-01",
            "different_device",
            "edge-switch-01 Console",
            "emg-01",
        ) in self.open_drift()
        assert CableDrift.objects.filter(port=self.port(1)).count() == 2

    def test_drift_that_opens_or_resolves_becomes_a_chat_event(self):
        from ..sync.apply import apply_plan

        self.cable(1, self.cisco)
        p, _ = self.run_sync(self.recabled())
        events = []
        Cable.objects.filter(terminations__termination_id=self.port(1).pk).delete()
        self.cable(3, self.cisco)
        p.observed = [x for x in self.recabled() if "attached" in x.facts]
        apply_plan(p, self.source, self.w["user"], events)
        assert sorted((e.kind, e.port, e.drift) for e in events) == [
            ("drift_resolved", 1, "disconnected"),
            ("drift_resolved", 3, "not_recorded"),
        ]
        assert all(e.source == "NetBox" and e.slc == "SLC-A" and e.lasted for e in events)
