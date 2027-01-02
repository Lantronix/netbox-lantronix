"""Direct SLC checks run by the change watch, under the NetBox test runner. No network: the SLC
read, the certificate read and the chat sender are patched."""

import uuid
from dataclasses import replace
from datetime import timedelta
from unittest import mock

from core.choices import JobStatusChoices
from core.models import Job, ObjectType
from dcim.models import Device
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from users.models import User

from ..forms import SlcCheckForm
from ..jobs import SyncJob, WatchJob
from ..models import DeviceLink, ModelRule, PercepxionDrift, PercepxionSource, SlcCheck
from ..percepxion.chat import Target
from ..percepxion.slccheck import FACTORY_PINS, SlcError, SlcPort, SlcRead
from ..slc_checks import SlcLoginConfigError, login_settings
from .netbox_fixtures import make_world
from .test_event_sync import A, B, TwoUnitClient, fake_percepxion, search_ports
from .test_jobs import make_job

PIN = "ab" * 32
OFFERED = "cd" * 32
LOGIN = {
    "username": "portcheck",
    "password": "pw",
    "password_changed": "2026-12-01",
    "networks": ["192.0.2.0/24"],
}
TARGETS = [Target("slack", "https://hooks.example.com/services/T0/B0/x")]


class _World(TestCase):
    def setUp(self):
        fake_percepxion(self)
        cache.clear()
        self.reads, self.offers, self.posts = [], [], []
        self.slc_ports = {1: SlcPort(1, "Managed", "sw1")}
        self.read_error = None
        self.login = dict(LOGIN)
        for patcher in (
            mock.patch(
                "netbox_lantronix.slc_checks.get_plugin_config",
                side_effect=lambda plugin, key: self.login if key == "slc_login" else None,
            ),
            mock.patch("netbox_lantronix.slc_checks.slccheck.read_ports", side_effect=self.read),
            mock.patch(
                "netbox_lantronix.slc_checks.slccheck.offered_fingerprint",
                side_effect=lambda host, **kw: self.offers.append(host) or OFFERED,
            ),
            mock.patch("netbox_lantronix.jobs._chat_targets", return_value=TARGETS),
            mock.patch(
                "netbox_lantronix.percepxion.chat.requests_sender",
                side_effect=lambda url, body: self.posts.append(body) or 200,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(setattr, TwoUnitClient, "devices", TwoUnitClient.devices)
        TwoUnitClient.devices = [replace(d, status="Connected") for d in TwoUnitClient.devices]
        TwoUnitClient.ports = search_ports()
        self.w = make_world()
        self.source = self.w["source"]
        ModelRule.objects.create(
            source=self.source,
            model="SLC9032",
            rj45_ports=32,
            usb_ports=0,
            device_type=self.w["dtype"],
        )
        job = make_job(self.source)
        SyncJob(job).run()
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
        PercepxionSource.objects.filter(pk=self.source.pk).update(watch_interval=1)
        self.link = DeviceLink.objects.get(percepxion_device_id=A)
        self.check = SlcCheck(link=self.link, cert_sha256=PIN)
        self.check.bind_pin()
        self.check.save()

    def read(self, host, pin, username, password, networks=()):
        self.reads.append((host, pin, username, password))
        self.networks = networks
        if self.read_error:
            raise self.read_error
        return SlcRead(dict(self.slc_ports), [], 3.1)

    def watch(self, due=True):
        if due:
            SlcCheck.objects.filter(pk=self.check.pk).update(
                checked=timezone.now() - timedelta(minutes=30)
            )
        job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(self.source),
            object_id=self.source.pk,
            name=WatchJob.name,
            job_id=uuid.uuid4(),
            status=JobStatusChoices.STATUS_RUNNING,
        )
        WatchJob(job).run()
        self.check.refresh_from_db()
        return job

    def titles(self):
        return [p["blocks"][0]["text"]["text"] for p in self.posts]


class SlcCheckRunTest(_World):
    def test_agreement_reads_once_and_records_ok(self):
        self.watch()
        self.assertEqual(len(self.reads), 1)
        _, pin, username, password = self.reads[0]
        self.assertEqual((pin, username, password), (PIN, "portcheck", "pw"))
        self.assertEqual(self.check.status, "ok")
        self.assertIsNotNone(self.check.last_success)
        self.assertEqual(self.check.pending, {})
        self.assertFalse(PercepxionDrift.objects.exists())

    def test_drift_needs_two_checks_then_closes_on_agreement(self):
        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.assertEqual(self.check.pending, {"1": ["state", "Managed", "Disconnected"]})
        self.assertFalse(PercepxionDrift.objects.exists())
        self.watch()
        drift = PercepxionDrift.objects.get()
        self.assertEqual(
            (drift.port_number, drift.kind, drift.percepxion, drift.slc, drift.closed),
            (1, "state", "Managed", "Disconnected", None),
        )
        self.assertEqual(self.titles(), ["Percepxion out of step on port 1"])
        # Percepxion catches up.
        TwoUnitClient.ports = search_ports(a_state="Disconnected")
        self.watch()
        drift.refresh_from_db()
        self.assertIsNotNone(drift.closed)
        self.assertEqual(self.titles()[-1], "Percepxion back in step on port 1")

    def test_allowed_networks_reach_the_reader(self):
        self.login["networks"] = ["192.0.2.0/24"]
        self.watch()
        self.assertEqual([str(n) for n in self.networks], ["192.0.2.0/24"])

    def test_not_due_means_no_read(self):
        self.watch()
        self.watch(due=False)
        self.assertEqual(len(self.reads), 1)

    def test_no_pin_reads_only_the_certificate(self):
        SlcCheck.objects.filter(pk=self.check.pk).update(cert_sha256="")
        self.watch()
        self.assertEqual(self.reads, [])
        self.assertEqual(len(self.offers), 1)
        self.assertEqual((self.check.status, self.check.offered_sha256), ("awaiting_pin", OFFERED))

    def test_a_changed_address_sends_no_login_until_pinned_again(self):
        self.assertTrue(self.check.pinned_address)
        DeviceLink.objects.filter(pk=self.link.pk).update(mgmt_ip="192.0.2.99")
        self.watch()
        self.assertEqual(self.reads, [])
        self.assertEqual(self.offers, ["192.0.2.99"])
        self.assertEqual(
            (self.check.status, self.check.offered_sha256, self.check.offered_address),
            ("address_changed", OFFERED, "192.0.2.99"),
        )
        # Pinning what was offered there binds the pin to that address; the next check reads.
        form = SlcCheckForm(
            instance=self.check,
            data={
                "link": self.link.pk,
                "enabled": True,
                "cert_sha256": PIN,
                "trust_offered": True,
                "offered_seen": OFFERED,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual((saved.cert_sha256, saved.pinned_address), (OFFERED, "192.0.2.99"))
        self.check.refresh_from_db()
        self.watch()
        self.assertEqual(self.reads[-1][:2], ("192.0.2.99", OFFERED))

    def test_pin_mismatch_records_the_offered_certificate(self):
        self.read_error = SlcError("pin_mismatch", "The SLC's certificate doesn't match the pin")
        self.watch()
        self.assertEqual((self.check.status, self.check.offered_sha256), ("pin_mismatch", OFFERED))

    def test_failed_read_keeps_open_drift(self):
        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.watch()
        self.read_error = SlcError("unreachable", "The SLC didn't answer")
        self.watch()
        self.assertEqual(self.check.status, "unreachable")
        self.assertTrue(PercepxionDrift.objects.filter(closed__isnull=True).exists())

    def test_percepxion_offline_skips_the_read(self):
        TwoUnitClient.devices = [replace(d, status="Disconnected") for d in TwoUnitClient.devices]
        self.watch()
        self.assertEqual(self.reads, [])
        self.assertEqual(self.check.status, "percepxion_offline")

    def test_no_login_skips_the_read(self):
        self.login = {}
        self.watch()
        self.assertEqual((self.reads, self.check.status), ([], "no_login"))

    def test_turning_the_check_off_closes_its_drift(self):
        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.watch()
        SlcCheck.objects.filter(pk=self.check.pk).update(enabled=False)
        self.watch()
        self.assertFalse(PercepxionDrift.objects.filter(closed__isnull=True).exists())
        self.assertEqual(len(self.reads), 2)

    def test_rights_and_password_age_warn(self):
        self.login["password_changed"] = "2020-01-01"
        self.watch()
        self.assertTrue(any("days old" in w for w in self.check.warnings))

    def test_only_checks_on_link_b_unaffected(self):
        self.watch()
        self.assertFalse(SlcCheck.objects.filter(link__percepxion_device_id=B).exists())


class SlcCheckPagesTest(_World):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create(username="admin", is_superuser=True)
        self.client.force_login(self.admin)

    def test_pages_render(self):
        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.watch()
        for name, args in (
            ("plugins:netbox_lantronix:slccheck_list", []),
            ("plugins:netbox_lantronix:slccheck", [self.check.pk]),
            ("plugins:netbox_lantronix:slccheck_add", []),
            ("plugins:netbox_lantronix:percepxiondrift_list", []),
        ):
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, name)
        detail = self.client.get(reverse("plugins:netbox_lantronix:slccheck", args=[self.check.pk]))
        self.assertContains(detail, "Disconnected")

    def test_form_normalizes_and_rejects_pins(self):
        link_b = DeviceLink.objects.get(percepxion_device_id=B)
        form = SlcCheckForm(
            data={"link": link_b.pk, "enabled": True, "cert_sha256": ":".join(["EF"] * 32)}
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().cert_sha256, "ef" * 32)
        bad = SlcCheckForm(data={"link": link_b.pk, "enabled": True, "cert_sha256": "abc"})
        self.assertFalse(bad.is_valid())

    def test_form_pins_the_offered_certificate(self):
        SlcCheck.objects.filter(pk=self.check.pk).update(
            cert_sha256="", offered_sha256=OFFERED, offered_address="192.0.2.10"
        )
        self.check.refresh_from_db()
        data = {"link": self.link.pk, "enabled": True, "cert_sha256": "", "trust_offered": True}
        # The page showed an older fingerprint: nothing is pinned.
        stale = SlcCheckForm(instance=self.check, data={**data, "offered_seen": "ef" * 32})
        self.assertFalse(stale.is_valid())
        form = SlcCheckForm(instance=self.check, data={**data, "offered_seen": OFFERED})
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual((saved.cert_sha256, saved.pinned_address), (OFFERED, "192.0.2.10"))

    def test_the_factory_certificate_cant_be_pinned(self):
        (factory,) = FACTORY_PINS
        typed = {"link": self.link.pk, "enabled": True, "cert_sha256": factory}
        self.assertFalse(SlcCheckForm(instance=self.check, data=typed).is_valid())
        self.check.refresh_from_db()
        self.check.offered_sha256 = factory
        offered = {**typed, "cert_sha256": "", "trust_offered": True, "offered_seen": factory}
        self.assertFalse(SlcCheckForm(instance=self.check, data=offered).is_valid())
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-detail", args=[self.check.pk])
        r = self.client.patch(url, {"cert_sha256": factory}, content_type="application/json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_a_list_of_checks_keeps_each_pin_with_its_own_address(self):
        link_b = DeviceLink.objects.get(percepxion_device_id=B)
        DeviceLink.objects.filter(pk=link_b.pk).update(mgmt_ip="192.0.2.20")
        SlcCheck.objects.all().delete()
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-list")
        body = [
            {"link": self.link.pk, "cert_sha256": PIN},
            {"link": link_b.pk, "cert_sha256": ""},
        ]
        for items in (body, body[::-1]):
            r = self.client.post(url, items, content_type="application/json")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(
                dict(SlcCheck.objects.values_list("link_id", "pinned_address")),
                {self.link.pk: "192.0.2.10", link_b.pk: ""},
            )
            SlcCheck.objects.all().delete()

    def test_checks_drift_and_metrics_stop_at_devices_the_user_may_view(self):
        from ..models import CableDrift
        from .netbox_fixtures import grant

        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.watch()
        api = "plugins-api:netbox_lantronix-api:"
        pages = (
            reverse("plugins:netbox_lantronix:slccheck_list"),
            reverse("plugins:netbox_lantronix:percepxiondrift_list"),
            reverse("plugins:netbox_lantronix:cabledrift_list"),
            reverse(api + "slccheck-list"),
            reverse(api + "metrics"),
        )
        one = reverse("plugins:netbox_lantronix:slccheck", args=[self.check.pk])
        self.assertContains(self.client.get(pages[-1]), 'device="SLC-A"')
        operator = User.objects.create(username="site-b")
        models = [SlcCheck, DeviceLink, PercepxionSource, PercepxionDrift, CableDrift]
        grant(operator, models, ["view", "add"])
        grant(operator, [Device], ["view"], constraints={"name": "SLC-B"})
        self.client.force_login(operator)
        for url in pages:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotContains(response, "SLC-A")
        self.assertContains(self.client.get(pages[-1]), 'device="SLC-B"')
        self.assertEqual(self.client.get(one).status_code, 404)
        SlcCheck.objects.all().delete()
        r = self.client.post(pages[3], {"link": self.link.pk}, content_type="application/json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertNotIn("SLC-A", r.content.decode())

    def test_api_keeps_results_read_only(self):
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-detail", args=[self.check.pk])
        response = self.client.patch(
            url,
            {"cert_sha256": ":".join(["EF"] * 32), "status": "ok", "warnings": ["x"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.check.refresh_from_db()
        self.assertEqual((self.check.cert_sha256, self.check.status), ("ef" * 32, ""))
        self.assertEqual(self.check.pinned_address, "192.0.2.10")

    def test_pinning_needs_its_own_permission(self):
        from ..views import _pin_guarded_form
        from .netbox_fixtures import grant

        operator = User.objects.create(username="operator")
        grant(operator, [SlcCheck], ["view", "add", "change"])
        grant(operator, [DeviceLink, Device], ["view"])
        form_class = _pin_guarded_form(operator)
        # Turning a check off is allowed; changing its pin isn't.
        off = form_class(
            instance=self.check, data={"link": self.link.pk, "enabled": False, "cert_sha256": PIN}
        )
        self.assertTrue(off.is_valid(), off.errors)
        repin = form_class(
            instance=self.check,
            data={"link": self.link.pk, "enabled": True, "cert_sha256": "ef" * 32},
        )
        self.assertFalse(repin.is_valid())
        self.client.force_login(operator)
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-detail", args=[self.check.pk])
        response = self.client.patch(
            url, {"cert_sha256": "ef" * 32}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            self.client.patch(url, {"enabled": False}, content_type="application/json").status_code,
            200,
        )
        self.check.refresh_from_db()
        self.assertEqual((self.check.cert_sha256, self.check.enabled), (PIN, False))

    def test_saving_the_same_pin_never_rebinds_it(self):
        from .netbox_fixtures import grant

        operator = User.objects.create(username="operator2")
        grant(operator, [SlcCheck], ["view", "change"])
        grant(operator, [DeviceLink, Device], ["view"])
        DeviceLink.objects.filter(pk=self.link.pk).update(mgmt_ip="192.0.2.99")
        self.client.force_login(operator)
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-detail", args=[self.check.pk])
        for body in ({"cert_sha256": PIN}, {"link": self.link.pk}, {"enabled": True}):
            response = self.client.patch(url, body, content_type="application/json")
            self.assertEqual(response.status_code, 200, (body, response.content))
            self.check.refresh_from_db()
            self.assertEqual(self.check.pinned_address, "192.0.2.10", body)

    def test_pin_permission_constraints_apply(self):
        from .netbox_fixtures import grant

        operator = User.objects.create(username="operator3")
        grant(operator, [SlcCheck], ["view", "change"])
        grant(operator, [DeviceLink, Device], ["view"])
        # May pin only checks on SLC-B.
        grant(operator, [SlcCheck], ["pin"], constraints={"link__device__name": "SLC-B"})
        self.client.force_login(operator)
        url = reverse("plugins-api:netbox_lantronix-api:slccheck-detail", args=[self.check.pk])
        response = self.client.patch(
            url, {"cert_sha256": "ef" * 32}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 403)
        from ..views import _pin_guarded_form

        form = _pin_guarded_form(operator)(
            instance=self.check,
            data={"link": self.link.pk, "enabled": True, "cert_sha256": "ef" * 32},
        )
        self.assertFalse(form.is_valid())

    def test_metrics_report_checks_and_drift(self):
        self.slc_ports = {1: SlcPort(1, "Disconnected")}
        self.watch()
        self.watch()
        text = self.client.get(reverse("plugins-api:netbox_lantronix-api:metrics")).content.decode()
        self.assertIn(
            'lantronix_percepxion_drift{device_id="dev-0001",device="SLC-A",port="1",'
            'kind="state"} 1.0',
            text,
        )
        self.assertIn('lantronix_slc_check_up{device_id="dev-0001",device="SLC-A"} 1.0', text)


class LoginSettingsTest(TestCase):
    def test_validation(self):
        self.assertEqual(login_settings({}), {})
        ok = login_settings(
            {"username": "u", "password": "p", "interval_minutes": 30, "networks": ["10.0.0.0/8"]}
        )
        self.assertEqual((ok["interval"], ok["changed"]), (30, None))
        for bad in (
            "x",
            {"username": "u"},
            {"username": "u", "password": "p", "extra": 1},
            {"username": "u", "password": "p", "password_changed": "12/01/2026"},
            {"username": "u", "password": "p", "interval_minutes": 1},
            {"username": "u", "password": "p", "networks": ["nope"]},
            {"username": "u", "password": "p"},  # no networks: nothing would be contacted
        ):
            with self.assertRaises(SlcLoginConfigError):
                login_settings(bad)
