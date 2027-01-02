"""Chat posts from real syncs, under the NetBox test runner. No network: the sender is patched."""

from unittest import mock

from core.choices import JobStatusChoices
from core.models import Job
from django.core.cache import cache
from django.test import TestCase

from ..jobs import SyncJob
from ..models import ModelRule
from ..percepxion.chat import Target
from .netbox_fixtures import make_world
from .test_event_sync import A, TwoUnitClient, fake_percepxion, state
from .test_jobs import make_job

TARGETS = [Target("slack", "https://hooks.example.com/services/T0/B0/x")]


class ChatSyncTest(TestCase):
    def setUp(self):
        fake_percepxion(self)
        cache.clear()
        self.posts = []
        for patcher in (
            mock.patch("netbox_lantronix.jobs._chat_targets", return_value=TARGETS),
            mock.patch(
                "netbox_lantronix.percepxion.chat.requests_sender",
                side_effect=lambda url, body: self.posts.append(body) or 200,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.w = make_world()
        self.source = self.w["source"]
        ModelRule.objects.create(
            source=self.source,
            model="SLC9032",
            rj45_ports=32,
            usb_ports=0,
            device_type=self.w["dtype"],
        )
        TwoUnitClient.states = {A: {1: state(1)}, "dev-0002": {1: state(1)}}
        TwoUnitClient.port_state_error = None
        self.job = self.sync()

    def sync(self):
        job = make_job(self.source)
        SyncJob(job).run()
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
        return job

    def titles(self):
        return [p["blocks"][0]["text"]["text"] for p in self.posts]

    def test_first_sync_posts_nothing(self):
        self.assertEqual(self.posts, [])
        self.assertNotIn("chat", self.job.data)

    def test_detach_and_reattach_post_one_message_each(self):
        TwoUnitClient.states = {A: {1: state(1, attached=False)}, "dev-0002": {1: state(1)}}
        job = self.sync()
        self.assertEqual(self.titles(), ["Device removed from port 1"])
        self.assertIn("*SLC:* SLC-A", self.posts[0]["blocks"][1]["text"]["text"])
        self.assertEqual(job.data["chat"], {"posted": 1, "failed": 0})
        TwoUnitClient.states = {A: {1: state(1, hostname="sw9")}, "dev-0002": {1: state(1)}}
        self.sync()
        self.assertEqual(self.titles()[-1], "New device on port 1")

    def test_a_sync_with_no_change_posts_nothing(self):
        self.sync()
        self.assertEqual(self.posts, [])

    def test_a_failed_post_never_fails_the_sync(self):
        TwoUnitClient.states = {A: {1: state(1, attached=False)}, "dev-0002": {1: state(1)}}
        with (
            mock.patch("netbox_lantronix.percepxion.chat.requests_sender", side_effect=OSError),
            mock.patch("netbox_lantronix.percepxion.chat.time.sleep"),
        ):
            job = self.sync()
        self.assertEqual(job.data["chat"], {"posted": 0, "failed": 1})
