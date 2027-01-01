"""Runs whose worker was killed: running in NetBox, over in RQ."""

import uuid
from datetime import timedelta
from unittest import mock

from core.choices import JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectType
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from netbox.registry import registry
from rq.job import JobStatus

from .. import jobs
from ..jobs import InterruptedCheckJob, SyncJob, WatchJob
from ..models import PercepxionSource
from .netbox_fixtures import make_world

RUNNING = JobStatusChoices.STATUS_RUNNING


class InterruptedRunTest(TestCase):
    def setUp(self):
        self.source = make_world()["source"]
        PercepxionSource.objects.filter(pk=self.source.pk).update(
            sync_interval=60, watch_interval=1
        )
        self.source.refresh_from_db()
        self.user = get_user_model().objects.create_user("operator", is_superuser=True)
        self.tasks = {}  # job_id -> RQ status; a job that isn't here has no task
        queue = mock.Mock()
        queue.fetch_job.side_effect = self.fetch
        patcher = mock.patch.object(jobs.django_rq, "get_queue", return_value=queue)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, job_id):
        if job_id not in self.tasks:
            return None
        return mock.Mock(get_status=mock.Mock(return_value=self.tasks[job_id]))

    def job(self, runner, task=JobStatus.FAILED, interval=None, status=RUNNING, started=None):
        job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(self.source),
            object_id=self.source.pk,
            name=runner.name,
            job_id=uuid.uuid4(),
            status=status,
            interval=interval,
            user=self.user,
            started=started or timezone.now(),
        )
        if task:
            self.tasks[str(job.job_id)] = task
        return job

    def status(self, job):
        return Job.objects.get(pk=job.pk).status

    def waiting(self, runner):
        return runner.get_jobs(self.source).filter(status__in=jobs.WAITING_STATES)

    def check(self):
        InterruptedCheckJob(mock.Mock()).run()

    def test_check_is_a_system_job(self):
        self.assertEqual(
            registry["system_jobs"][InterruptedCheckJob], {"interval": jobs.INTERRUPTED_CHECK}
        )

    def test_check_ends_the_run_and_goes_on_with_its_schedule(self):
        for runner, interval in ((SyncJob, 60), (WatchJob, 1)):
            with self.subTest(runner.name):
                dead = self.job(runner, interval=interval)
                self.check()
                dead.refresh_from_db()
                self.assertEqual(dead.status, JobStatusChoices.STATUS_ERRORED)
                self.assertIn("worker stopped", dead.error)
                self.assertIsNotNone(dead.completed)
                self.check()  # adds nothing the second time
                new = self.waiting(runner).get()
                self.assertEqual((new.interval, new.user), (interval, self.user))

    def test_live_run_is_left_alone(self):
        for task in (JobStatus.STARTED, JobStatus.QUEUED):
            live = self.job(SyncJob, task=task, interval=60)
            self.check()
            self.assertEqual(self.status(live), RUNNING)
            self.assertFalse(self.waiting(SyncJob).exists())

    def test_run_without_a_task_is_ended_only_when_old(self):
        new = self.job(SyncJob, task=None)
        old = self.job(SyncJob, task=None, started=timezone.now() - timedelta(hours=2))
        self.check()
        self.assertEqual(self.status(new), RUNNING)
        self.assertEqual(self.status(old), JobStatusChoices.STATUS_ERRORED)

    def test_run_that_ends_during_the_check_keeps_its_result(self):
        job = self.job(SyncJob, interval=60)

        def finish(job_id):
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
            return self.fetch(job_id)

        with mock.patch.object(jobs.django_rq.get_queue(), "fetch_job", side_effect=finish):
            self.check()
        self.assertEqual(self.status(job), JobStatusChoices.STATUS_COMPLETED)
        self.assertFalse(self.waiting(SyncJob).exists())

    def test_existing_next_run_is_kept(self):
        self.job(SyncJob, interval=60)
        waiting = self.job(SyncJob, None, 60, JobStatusChoices.STATUS_SCHEDULED)
        self.check()
        self.assertEqual(self.waiting(SyncJob).get(), waiting)

    def test_no_new_schedule_for_a_one_time_run_a_changed_interval_or_a_disabled_source(self):
        self.job(SyncJob)
        self.job(SyncJob, interval=15)
        self.check()
        self.assertFalse(self.waiting(SyncJob).exists())
        PercepxionSource.objects.filter(pk=self.source.pk).update(enabled=False)
        dead = self.job(SyncJob, interval=60)
        self.check()
        self.assertEqual(self.status(dead), JobStatusChoices.STATUS_ERRORED)
        self.assertFalse(self.waiting(SyncJob).exists())

    def test_interrupted_sync_blocks_neither_sync_now_nor_the_next_sync(self):
        dead = self.job(SyncJob)
        self.assertFalse(jobs.sync_is_active(self.source))
        self.assertEqual(self.status(dead), JobStatusChoices.STATUS_ERRORED)
        self.job(SyncJob)
        run = self.job(SyncJob, task=JobStatus.STARTED)
        with mock.patch.object(SyncJob, "_read_and_plan", side_effect=JobFailed("reached")):
            with self.assertRaisesMessage(JobFailed, "reached"):
                SyncJob(run).run()

    def test_saving_the_source_restarts_an_interrupted_schedule(self):
        self.job(SyncJob, interval=60)
        self.job(WatchJob, interval=1)
        jobs.schedule(self.source, self.user)
        jobs.schedule_watch(self.source, self.user)
        self.assertEqual(self.waiting(SyncJob).count(), 1)
        self.assertEqual(self.waiting(WatchJob).count(), 1)

    def test_schedule_stops_when_its_user_can_no_longer_sync(self):
        for change in ({"is_superuser": False}, {"is_superuser": True, "is_active": False}):
            get_user_model().objects.filter(pk=self.user.pk).update(**change)
            dead = self.job(SyncJob, interval=60)
            with self.assertLogs("netbox_lantronix.sync", "WARNING") as logs:
                self.check()
            self.assertIn("can no longer sync", " ".join(logs.output))
            self.assertEqual(self.status(dead), JobStatusChoices.STATUS_ERRORED)
            self.assertFalse(self.waiting(SyncJob).exists())

    def test_suspended_schedule_is_not_brought_back(self):
        # Interrupted, but RQ notices only after the source was suspended.
        dead = self.job(SyncJob, task=JobStatus.STARTED, interval=60)
        watch = self.job(WatchJob, task=JobStatus.STARTED, interval=1)
        jobs.suspend(self.source)
        self.tasks.update({str(j.job_id): JobStatus.FAILED for j in (dead, watch)})
        self.check()
        self.assertEqual(self.status(dead), JobStatusChoices.STATUS_ERRORED)
        self.assertFalse(self.waiting(SyncJob).exists() or self.waiting(WatchJob).exists())

    def test_suspending_during_a_run_stops_the_next_one(self):
        for runner, step, interval in (
            (SyncJob, "_read_and_plan", 60),
            (WatchJob, "_check", 1),
        ):
            for suspended in (True, False):
                with self.subTest(runner.name, suspended=suspended):
                    job = self.job(runner, JobStatus.STARTED, interval, started=None)
                    Job.objects.filter(pk=job.pk).update(
                        status=JobStatusChoices.STATUS_PENDING, started=None
                    )
                    job.refresh_from_db()

                    def work(*args, suspended=suspended, **kwargs):
                        if suspended:
                            jobs.suspend(self.source)
                        raise JobFailed("done")

                    with (
                        mock.patch.object(runner, step, side_effect=work),
                        mock.patch.object(runner, "enqueue") as enqueue,
                    ):
                        runner.handle(job)
                    self.assertEqual(self.status(job), JobStatusChoices.STATUS_FAILED)
                    self.assertEqual(enqueue.called, not suspended)
