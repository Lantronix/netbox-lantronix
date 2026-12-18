"""The metrics endpoint and the snapshot the change watch stores, under the NetBox test runner."""

import secrets
import uuid

from core.choices import JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectType
from dcim.models import ConsoleServerPort
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from users.models import Token, User

from ..jobs import SyncJob, WatchJob, metrics_key
from ..models import CableDrift, ModelRule, PercepxionSource
from ..percepxion.client import PercepxionUnavailable
from .netbox_fixtures import grant, make_world
from .test_event_sync import TwoUnitClient, fake_percepxion, search_ports
from .test_jobs import make_job

URL = "plugins-api:netbox_lantronix-api:metrics"
TOKEN = secrets.token_hex(20)  # a v1 token: 40 hex characters


class MetricsTest(TestCase):
    def setUp(self):
        fake_percepxion(self)
        cache.clear()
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
        # Straight to the database: saving through the model would schedule the watch.
        PercepxionSource.objects.filter(pk=self.source.pk).update(watch_interval=1)
        self.admin = User.objects.create(username="admin", is_superuser=True)

    def watch(self):
        job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(self.source),
            object_id=self.source.pk,
            name=WatchJob.name,
            job_id=uuid.uuid4(),
            status=JobStatusChoices.STATUS_RUNNING,
        )
        WatchJob(job).run()

    def scrape(self, user=None, **headers):
        if user is not None:
            self.client.force_login(user)
        return self.client.get(reverse(URL), **headers)

    def test_watch_snapshot_is_served_without_calling_percepxion(self):
        TwoUnitClient.ports = search_ports(b_state="Disconnected")
        self.watch()
        logins = TwoUnitClient.logins
        response = self.scrape(self.admin)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain; version=0.0.4"))
        text = response.content.decode()
        self.assertIn("percepxion_exporter_up 1.0", text)
        self.assertIn('percepxion_device_info{device_id="dev-0001",device="SLC-A"', text)
        self.assertIn(
            'percepxion_port_state{device_id="dev-0001",device="SLC-A",port="1",'
            'state="Managed"} 1.0',
            text,
        )
        self.assertIn(
            'percepxion_port_attached{device_id="dev-0002",device="SLC-B",port="1"} 0.0', text
        )
        self.assertEqual(TwoUnitClient.logins, logins)

    def test_anonymous_scrape_is_refused(self):
        self.assertIn(self.scrape().status_code, (401, 403))

    def test_token_needs_permission_to_view_sources(self):
        user = User.objects.create(username="prometheus")
        token = Token(user=user, version=1, write_enabled=False)
        token.token = TOKEN
        token.save()
        auth = {"HTTP_AUTHORIZATION": f"Token {TOKEN}"}
        self.assertEqual(self.scrape(**auth).status_code, 403)
        grant(user, [PercepxionSource, CableDrift], ["view"])
        self.assertEqual(self.scrape(**auth).status_code, 200)

    def test_only_viewable_sources_are_reported(self):
        self.watch()
        user = User.objects.create(username="partial")
        grant(user, [PercepxionSource], ["view"], constraints={"name": "another"})
        text = self.scrape(user).content.decode()
        self.assertIn("percepxion_exporter_up 0.0", text)
        self.assertNotIn("dev-0001", text)

    def test_stale_or_missing_snapshot_reports_down(self):
        self.assertIn("percepxion_exporter_up 0.0", self.scrape(self.admin).content.decode())
        self.watch()
        snap = cache.get(metrics_key(self.source.pk))
        cache.set(metrics_key(self.source.pk), {**snap, "last_success": snap["last_success"] - 181})
        self.assertIn("percepxion_exporter_up 0.0", self.scrape(self.admin).content.decode())

    def test_failed_watch_counts_an_error_and_keeps_the_last_read(self):
        self.watch()
        TwoUnitClient.port_search_error = PercepxionUnavailable("timeout")
        try:
            with self.assertRaises(JobFailed):
                self.watch()
        finally:
            TwoUnitClient.port_search_error = None
        text = self.scrape(self.admin).content.decode()
        self.assertIn('percepxion_exporter_errors_total{stage="port_search"} 1.0', text)
        self.assertIn('percepxion_device_info{device_id="dev-0001"', text)

    def test_open_drift_is_a_metric(self):
        self.watch()
        port = ConsoleServerPort.objects.get(device__name="SLC-A", name="Port-01")
        drift = CableDrift.objects.create(
            source=self.source,
            port=port,
            kind="disconnected",
            recorded="edge-01 Console",
            reported="Disconnected",
            opened="2026-12-18T00:00:00Z",
            last_seen="2026-12-18T00:00:00Z",
        )
        line = (
            'lantronix_cable_drift{device_id="dev-0001",device="SLC-A",port="1",'
            'kind="disconnected"} 1.0'
        )
        self.assertIn(line, self.scrape(self.admin).content.decode())
        CableDrift.objects.filter(pk=drift.pk).update(closed="2026-12-18T01:00:00Z")
        self.assertNotIn(line, self.scrape(self.admin).content.decode())
