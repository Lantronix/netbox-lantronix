"""SyncJob under the NetBox test runner."""

import uuid
from dataclasses import replace
from unittest import mock

from core.choices import JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectType
from dcim.models import Device, DeviceType
from django.test import TestCase
from django.utils import timezone

from ..jobs import SyncJob, apply_schedule_for, schedule, suspend, sync_is_active
from ..models import DeviceLink, ModelRule, PercepxionSource, SyncFinding
from ..percepxion.client import AuthError, PercepxionUnavailable
from ..percepxion.records import PxDevice
from .netbox_fixtures import ORG, make_world, px_device, px_port

SECRET = "sup3r-secret-pw"


class FakeClient:
    devices = [px_device()]
    ports = [px_port(1, name="SLC-B")]
    fail_login = False

    def __init__(self, url, username, password, **kw):
        self.password = password

    def login(self):
        if self.fail_login:
            raise AuthError("POST /v2/user/login returned 401")

    def iter_devices(self):
        return iter(self.devices)

    def iter_ports(self):
        return iter(self.ports)

    stored_jobs = {}
    tenant_ids = []

    def sysconfig_jobs(self, tenant_id=None):
        FakeClient.tenant_ids.append(("jobs", tenant_id))
        return dict(FakeClient.stored_jobs)

    def cli_output(self, job_group_id, device_id, tenant_id=None):
        FakeClient.tenant_ids.append(("cli", tenant_id))
        return FakeClient.answer if FakeClient.asked else None

    asked = []
    answer = None

    def request_sysconfig(self, device_ids, tenant_id=None):
        FakeClient.asked.append((list(device_ids), tenant_id))
        return "jg-new"

    def cli_output_count(self, job_group_id, device_ids, tenant_id=None):
        return len(device_ids) if FakeClient.answer else 0

    logouts = 0

    def logout(self):
        FakeClient.logouts += 1

    port_state_error = None
    port_state_calls = []

    def port_states(self, device_id, org_id=None):
        FakeClient.port_state_calls.append(device_id)
        if self.port_state_error:
            raise self.port_state_error
        return {}

    port_ssh_result = {1: 3001, 2: 0, 3: 22003}
    port_ssh_error = None
    port_ssh_calls = []

    def port_ssh(self, device_id, org_id=None):
        FakeClient.port_ssh_calls.append((device_id, org_id))
        if self.port_ssh_error:
            raise self.port_ssh_error
        return dict(self.port_ssh_result)


def make_job(source, status=JobStatusChoices.STATUS_RUNNING, interval=None):
    return Job.objects.create(
        object_type=ObjectType.objects.get_for_model(source),
        object_id=source.pk,
        name=SyncJob.name,
        job_id=uuid.uuid4(),
        status=status,
        interval=interval,
    )


ENDPOINTS = {
    "percepxion-sandbox": {
        "url": "https://px.example.com/api",
        "username": "svc",
        "password": SECRET,
    }
}


@mock.patch("netbox_lantronix.jobs.PercepxionClient", FakeClient)
@mock.patch(
    "netbox_lantronix.models.get_plugin_config",
    lambda p, k: ENDPOINTS if k == "endpoints" else None,
)
class SyncJobTest(TestCase):
    def setUp(self):
        self.w = make_world()
        self.source = self.w["source"]
        ModelRule.objects.create(
            source=self.source,
            model="SLC9032",
            rj45_ports=32,
            usb_ports=0,
            device_type=self.w["dtype"],
        )
        FakeClient.fail_login = False
        FakeClient.stored_jobs = {}
        FakeClient.asked = []
        FakeClient.answer = None
        FakeClient.tenant_ids = []
        FakeClient.port_state_calls = []
        FakeClient.port_ssh_calls = []
        FakeClient.logouts = 0

    def test_run_creates_and_records_counts(self):
        job = make_job(self.source)
        SyncJob(job).run()
        self.assertTrue(Device.objects.filter(name="SLC-A").exists())
        self.assertEqual(job.data["devices"]["created"], 1)

    def sync(self):
        """One finished sync run."""
        job = make_job(self.source)
        SyncJob(job).run()
        Job.objects.filter(pk=job.pk).update(
            status=JobStatusChoices.STATUS_COMPLETED, started=timezone.now(), data=job.data
        )

    def test_port_ssh_settings_are_stored_on_the_link(self):
        self.sync()
        link = DeviceLink.objects.get(percepxion_device_id="dev-0001")
        self.assertEqual(link.ssh_ports, {"1": 3001, "2": 0, "3": 22003})
        self.assertEqual(FakeClient.port_ssh_calls, [("dev-0001", ORG)])

    def test_port_ssh_settings_follow_a_change_on_the_unit(self):
        self.sync()
        with mock.patch.object(FakeClient, "port_ssh_result", {1: 4001}):
            self.sync()
        link = DeviceLink.objects.get(percepxion_device_id="dev-0001")
        self.assertEqual(link.ssh_ports, {"1": 4001})

    def test_unreadable_port_ssh_settings_keep_the_last_known_ports(self):
        self.sync()
        error = PercepxionUnavailable("POST /v1/telemetry/config/edit returned HTTP 400")
        with mock.patch.object(FakeClient, "port_ssh_error", error):
            self.sync()  # the run still succeeds
        link = DeviceLink.objects.get(percepxion_device_id="dev-0001")
        self.assertEqual(link.ssh_ports, {"1": 3001, "2": 0, "3": 22003})

    def test_endpoint_can_turn_the_port_configuration_read_off(self):
        self.sync()
        FakeClient.port_ssh_calls = []
        off = {"percepxion-sandbox": {**ENDPOINTS["percepxion-sandbox"], "read_port_config": False}}
        with mock.patch(
            "netbox_lantronix.models.get_plugin_config",
            lambda p, k: off if k == "endpoints" else None,
        ):
            self.sync()
        self.assertEqual(FakeClient.port_ssh_calls, [])
        self.assertEqual(DeviceLink.objects.get(percepxion_device_id="dev-0001").ssh_ports, {})

    def test_other_organizations_devices_get_no_configuration_read(self):
        other = PxDevice(
            "dev-0009", "OTHER-TENANT", "000000000009", "SLC9032", 32, 0,
            frozenset({"org-9999"}), None, "SLC",
        )  # fmt: skip
        with mock.patch.object(FakeClient, "devices", [px_device(), other]):
            self.sync()
        self.assertEqual(FakeClient.port_ssh_calls, [("dev-0001", ORG)])

    def test_sysconfig_reads_pass_the_organization(self):
        # project_admin sessions get HTTP 400 on these searches without tenant_id.
        FakeClient.stored_jobs = {"dev-0001": [("jg-0001", "2026-11-10T00:00:00Z", True)]}
        SyncJob(make_job(self.source)).run()
        self.assertEqual(FakeClient.tenant_ids, [("jobs", ORG), ("cli", ORG)])
        self.assertEqual(FakeClient.asked, [])  # the model rule settles it

    def test_an_ambiguous_unit_is_asked_for_its_model_and_created_in_the_same_run(self):
        ModelRule.objects.all().delete()
        FakeClient.answer = "Model: SLC9032   Power Supply: AC, 2 power supplies\\n"
        connected = replace(px_device(), status="Connected")
        with mock.patch.object(FakeClient, "devices", [connected]):
            self.sync()
        self.assertEqual(FakeClient.asked, [(["dev-0001"], ORG)])
        link = DeviceLink.objects.get(percepxion_device_id="dev-0001")
        self.assertEqual(link.type_source, "sysconfig")
        self.assertFalse(SyncFinding.objects.filter(kind="ambiguous_model").exists())

    def test_a_disconnected_ambiguous_unit_is_a_finding_that_says_what_happens_next(self):
        ModelRule.objects.all().delete()
        with mock.patch.object(
            FakeClient, "devices", [replace(px_device(), status="Disconnected")]
        ):
            self.sync()
        self.assertEqual(FakeClient.asked, [])
        detail = SyncFinding.objects.get(kind="ambiguous_model").detail
        self.assertIn("once it reconnects", detail)
        self.assertIn("lantronix-slc9032-16e", detail)

    def test_a_settled_finding_leaves_the_findings_list(self):
        from django.urls import reverse
        from users.models import User

        ModelRule.objects.all().delete()
        self.client.force_login(User.objects.create(username="viewer", is_superuser=True))
        url = reverse("plugins:netbox_lantronix:syncfinding_list")
        self.sync()
        self.assertEqual(self.client.get(url).context["table"].paginator.count, 1)
        first = SyncFinding.objects.get(kind="ambiguous_model")
        self.sync()  # found again: listed once, not once per run
        self.assertEqual(self.client.get(url).context["table"].paginator.count, 1)
        FakeClient.answer = "Model: SLC9032   Power Supply: AC, 2 power supplies\\n"
        with mock.patch.object(FakeClient, "devices", [replace(px_device(), status="Connected")]):
            self.sync()
        self.assertEqual(self.client.get(url).context["table"].paginator.count, 0)
        earlier = self.client.get(url, {"job": first.job_id})
        self.assertEqual(earlier.context["table"].paginator.count, 1)

    def test_endpoint_can_turn_model_identification_off(self):
        ModelRule.objects.all().delete()
        off = {"percepxion-sandbox": {**ENDPOINTS["percepxion-sandbox"], "identify_models": False}}
        with (
            mock.patch(
                "netbox_lantronix.models.get_plugin_config",
                lambda p, k: off if k == "endpoints" else None,
            ),
            mock.patch.object(FakeClient, "devices", [replace(px_device(), status="Connected")]),
        ):
            self.sync()
        self.assertEqual(FakeClient.asked, [])
        self.assertTrue(SyncFinding.objects.filter(kind="ambiguous_model").exists())

    def test_a_connected_slc8000_is_asked_and_created_with_its_exact_type(self):
        maker = DeviceType.objects.first().manufacturer
        for sku in ("SLC80322201S", "SLC80322201G"):
            slug = f"lantronix-{sku.lower()}"
            DeviceType.objects.create(manufacturer=maker, model=sku, slug=slug)
        unit = replace(px_device(), model="SLC8032", rj45_ports=32, usb_ports=0, status="Connected")
        FakeClient.answer = (
            "Model: SLC8032   Power Supply: AC, 2 power supplies\\n"
            "I/O Module Type(s): RJ45-16, RJ45-16, \\nNIC Board Type: N/A\\n"
        )
        taa = {"percepxion-sandbox": {**ENDPOINTS["percepxion-sandbox"], "taa_models": True}}
        for endpoints, slug in ((taa, "slc80322201g"), (ENDPOINTS, "slc80322201s")):
            FakeClient.asked = []
            with (
                mock.patch(
                    "netbox_lantronix.models.get_plugin_config",
                    lambda p, k, e=endpoints: e if k == "endpoints" else None,
                ),
                mock.patch.object(FakeClient, "devices", [unit]),
            ):
                self.sync()
            device = Device.objects.get(name=unit.name)
            self.assertEqual(device.device_type.slug, f"lantronix-{slug}")
            self.assertEqual(FakeClient.asked, [(["dev-0001"], ORG)])
            device.delete()

    def test_other_organizations_devices_get_no_telemetry_call_and_no_name_in_findings(self):
        other = PxDevice(
            "dev-0009", "OTHER-TENANT", "000000000009", "SLC9032", 32, 0,
            frozenset({"org-9999"}), None, "SLC",
        )  # fmt: skip
        ports = [px_port(1, name="SLC-B"), px_port(1, pxid="dev-0009")]
        job = make_job(self.source)
        with (
            mock.patch.object(FakeClient, "devices", [px_device(), other]),
            mock.patch.object(FakeClient, "ports", ports),
        ):
            SyncJob(job).run()
        self.assertEqual(FakeClient.port_state_calls, ["dev-0001"])
        finding = SyncFinding.objects.get(source=self.source, kind="out_of_org")
        self.assertEqual((finding.device_name, finding.percepxion_device_id), ("", ""))
        self.assertFalse(Device.objects.filter(name="OTHER-TENANT").exists())

    def test_organization_outside_the_endpoint_allowlist_fails_before_any_login(self):
        limited = {
            "percepxion-sandbox": {**ENDPOINTS["percepxion-sandbox"], "organizations": ["x"]}
        }
        with (
            mock.patch(
                "netbox_lantronix.models.get_plugin_config",
                lambda p, k: limited if k == "endpoints" else None,
            ),
            mock.patch("netbox_lantronix.jobs.PercepxionClient") as client,
            self.assertRaises(JobFailed) as exc,
        ):
            SyncJob(make_job(self.source)).run()
        client.assert_not_called()
        self.assertIn("isn't configured to sync this source's organization", str(exc.exception))
        self.source.refresh_from_db()
        self.assertIsNone(self.source.backoff_until)

    def test_refused_read_fails_the_run_without_a_login_backoff(self):
        # A 403 on a read is not a rejected login: no backoff, so Sync now still works.
        denied = PercepxionUnavailable("POST /v3/device/search not authorized (HTTP 403)")
        with (
            mock.patch.object(FakeClient, "iter_devices", side_effect=denied),
            self.assertRaises(JobFailed) as exc,
        ):
            SyncJob(make_job(self.source)).run()
        self.assertIn("Percepxion read failed", str(exc.exception))
        self.source.refresh_from_db()
        self.assertIsNone(self.source.backoff_until)

    def test_session_is_ended_after_a_good_run_and_after_a_failed_read(self):
        SyncJob(make_job(self.source)).run()
        self.assertEqual(FakeClient.logouts, 1)
        Job.objects.all().update(status=JobStatusChoices.STATUS_COMPLETED)
        denied = PercepxionUnavailable("POST /v3/device/search returned HTTP 500")
        with (
            mock.patch.object(FakeClient, "iter_devices", side_effect=denied),
            self.assertRaises(JobFailed),
        ):
            SyncJob(make_job(self.source)).run()
        self.assertEqual(FakeClient.logouts, 2)

    def test_unreadable_sysconfig_does_not_stop_the_run(self):
        # The model rule from setUp settles the type once the stored output can't be read.
        FakeClient.stored_jobs = {"dev-0001": [("jg-0001", "2026-11-10T00:00:00Z", True)]}
        refused = PercepxionUnavailable("POST /v1/telemetry/result/search returned HTTP 400")
        job = make_job(self.source)
        with mock.patch.object(FakeClient, "cli_output", side_effect=refused):
            SyncJob(job).run()
        self.assertTrue(Device.objects.filter(name="SLC-A").exists())
        self.assertIn("show sysconfig output unavailable", str(job.log_entries))

    def test_port_state_failure_keeps_the_run_going(self):
        with mock.patch.object(FakeClient, "port_state_error", PercepxionUnavailable("HTTP 500")):
            SyncJob(make_job(self.source)).run()
        self.assertTrue(Device.objects.filter(name="SLC-A").exists())

    def test_rejected_login_fails_backs_off_and_hides_password(self):
        FakeClient.fail_login = True
        job = make_job(self.source)
        with self.assertRaises(JobFailed) as exc:
            SyncJob(job).run()
        self.source.refresh_from_db()
        self.assertIsNotNone(self.source.backoff_until)
        self.assertNotIn(SECRET, str(exc.exception))
        self.assertNotIn(SECRET, job.error or "")
        self.assertNotIn(SECRET, str(job.log_entries))
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_FAILED)
        # Backoff blocks the next run without contacting Percepxion.
        FakeClient.fail_login = False
        with self.assertRaises(JobFailed):
            SyncJob(make_job(self.source, JobStatusChoices.STATUS_COMPLETED)).run()
        self.assertFalse(Device.objects.exists())
        # Sync now with the same rejected credentials stays blocked.
        with self.assertRaises(JobFailed):
            SyncJob(make_job(self.source, JobStatusChoices.STATUS_COMPLETED)).run(manual=True)
        self.assertFalse(Device.objects.exists())
        # Sync now after the credentials are fixed tries at once and clears the backoff.
        fixed = {"percepxion-sandbox": {**ENDPOINTS["percepxion-sandbox"], "password": "new-pw"}}
        with mock.patch(
            "netbox_lantronix.models.get_plugin_config",
            lambda p, k: fixed if k == "endpoints" else None,
        ):
            SyncJob(make_job(self.source, JobStatusChoices.STATUS_COMPLETED)).run(manual=True)
        self.source.refresh_from_db()
        self.assertTrue(Device.objects.exists())
        self.assertIsNone(self.source.backoff_until)

    # -- through JobRunner.handle, the way the worker runs it -----------------------------------

    def test_handle_completes_the_job_and_stores_counts(self):
        job = make_job(self.source, JobStatusChoices.STATUS_PENDING)
        with mock.patch.object(SyncJob, "enqueue") as enqueue:
            SyncJob.handle(job, manual=True)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data["devices"]["created"], 1)
        enqueue.assert_not_called()  # a one-off run schedules nothing

    def test_a_device_without_port_telemetry_is_named_in_the_log(self):
        job = mock.Mock()
        client = mock.Mock()
        client.port_states.return_value = {}
        source = mock.Mock(organization_id="org")
        device = mock.Mock(device_id="d1", org_ids={"org"})
        device.name = "SLC-A"
        port = mock.Mock(device_id="d1", number=1)
        self.assertEqual(SyncJob._with_port_states(job, client, source, [device], [port]), [port])
        message = job.logger.warning.call_args[0][0]
        self.assertIn("no port telemetry for SLC-A", message)
        self.assertIn("Turn on telemetry", message)

    def test_handle_keeps_the_failure_reason_on_the_job(self):
        FakeClient.fail_login = True
        job = make_job(self.source, JobStatusChoices.STATUS_PENDING)
        with self.assertLogs("netbox_lantronix.sync", "WARNING"):
            SyncJob.handle(job, manual=True)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn("rejected the login", job.error)
        self.assertNotIn(SECRET, job.error)

    def test_handle_schedules_the_next_periodic_run_only_for_the_live_chain(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        live = make_job(self.source, JobStatusChoices.STATUS_PENDING, interval=15)
        with mock.patch.object(SyncJob, "enqueue") as enqueue:
            SyncJob.handle(live)
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["interval"], 15)
        # A run left over from an old interval ends its chain: nothing is scheduled after it.
        stale = make_job(self.source, JobStatusChoices.STATUS_PENDING, interval=60)
        with mock.patch.object(SyncJob, "enqueue") as enqueue:
            SyncJob.handle(stale)
        enqueue.assert_not_called()

    def test_refuses_while_another_run_is_running(self):
        make_job(self.source)
        with self.assertRaises(JobFailed):
            SyncJob(make_job(self.source)).run()

    def test_disabled_source_fails(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(enabled=False)
        self.source.refresh_from_db()
        with self.assertRaises(JobFailed):
            SyncJob(make_job(self.source)).run()

    def test_failure_reason_reaches_the_worker_log(self):
        FakeClient.fail_login = True
        job = make_job(self.source)
        with (
            self.assertLogs("netbox_lantronix.sync", "WARNING") as logs,
            self.assertRaises(JobFailed),
        ):
            SyncJob(job).run()
        line = logs.output[0]
        self.assertIn(f"'{self.source}'", line)
        self.assertIn(f"job {job.pk}", line)
        self.assertIn("rejected the login", line)
        self.assertNotIn(SECRET, line)

    def test_unexpected_error_reaches_the_worker_log(self):
        job = make_job(self.source)
        with (
            mock.patch("netbox_lantronix.jobs._sync_user", side_effect=RuntimeError("boom")),
            self.assertLogs("netbox_lantronix.sync", "ERROR") as logs,
            self.assertRaises(RuntimeError),
        ):
            SyncJob(job).run()
        self.assertIn("errored", logs.output[0])
        self.assertIn("RuntimeError: boom", logs.output[0])

    def test_schedule_and_suspend(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        with mock.patch.object(SyncJob, "enqueue") as enqueue:
            schedule(self.source)
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["interval"], 15)
        scheduled = make_job(self.source, JobStatusChoices.STATUS_SCHEDULED)
        Job.objects.filter(pk=scheduled.pk).update(interval=15)
        suspend(self.source)
        self.assertFalse(SyncJob.get_jobs(self.source).filter(interval__isnull=False).exists())

    def test_apply_schedule_for_requires_sync_action(self):
        from users.models import User

        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        plain = User.objects.create(username="plain")
        with mock.patch("netbox_lantronix.jobs.schedule") as sched:
            self.assertFalse(apply_schedule_for(self.source, plain))
            sched.assert_not_called()
            self.assertTrue(apply_schedule_for(self.source, self.w["user"]))
            sched.assert_called_once()

    def test_sync_is_active(self):
        self.assertFalse(sync_is_active(self.source))
        make_job(self.source, JobStatusChoices.STATUS_PENDING)
        self.assertTrue(sync_is_active(self.source))

    def periodic(self):
        return SyncJob.get_jobs(self.source).filter(interval__isnull=False)

    def test_schedule_keeps_sync_now_and_never_doubles_the_chain(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        sync_now = make_job(self.source, JobStatusChoices.STATUS_PENDING)
        make_job(self.source, JobStatusChoices.STATUS_SCHEDULED, interval=15)
        make_job(self.source, JobStatusChoices.STATUS_SCHEDULED, interval=15)
        make_job(self.source, JobStatusChoices.STATUS_SCHEDULED, interval=60)
        schedule(self.source)
        schedule(self.source)
        self.assertTrue(Job.objects.filter(pk=sync_now.pk).exists())
        self.assertEqual(list(self.periodic().values_list("interval", flat=True)), [15])

    def test_schedule_while_periodic_run_in_progress_adds_nothing(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        running = make_job(self.source, JobStatusChoices.STATUS_RUNNING, interval=15)
        with mock.patch.object(SyncJob, "enqueue") as enqueue:
            schedule(self.source)
            suspend(self.source)
        enqueue.assert_not_called()
        self.assertTrue(Job.objects.filter(pk=running.pk).exists())

    def test_stale_or_duplicate_chain_stops_without_syncing(self):
        PercepxionSource.objects.filter(pk=self.source.pk).update(sync_interval=15)
        self.source.refresh_from_db()
        for interval, duplicate in ((60, False), (15, True)):
            other = duplicate and make_job(self.source, JobStatusChoices.STATUS_SCHEDULED, 15)
            job = make_job(self.source, interval=interval)
            with mock.patch("netbox_lantronix.jobs.PercepxionClient") as client:
                SyncJob(job).run()
            client.assert_not_called()
            self.assertIsNone(job.interval)
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
            if other:
                other.delete()
        job = make_job(self.source, interval=15)  # the one live chain keeps going
        SyncJob(job).run()
        self.assertEqual(job.interval, 15)
        self.assertTrue(Device.objects.filter(name="SLC-A").exists())
