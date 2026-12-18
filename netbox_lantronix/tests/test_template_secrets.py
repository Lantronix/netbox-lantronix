"""Endpoint credentials can't be reached from NetBox templates. Runs under manage.py test.

Export templates, config templates, custom links and webhooks render against model objects in
a sandbox that allows any public attribute, so nothing reachable from a source, a device link
or a device may lead to the endpoint settings.
"""

from unittest import mock

from dcim.models import Device
from django.test import TestCase
from jinja2.exceptions import SecurityError, UndefinedError
from utilities.jinja2 import render_jinja2

from ..models import DeviceLink, endpoint_settings
from .netbox_fixtures import make_world

PASSWORD = "template-must-not-see-this"
ENDPOINTS = {
    "percepxion-sandbox": {
        "url": "https://px.example.com/api",
        "username": "svc",
        "password": PASSWORD,
        "webhook_secrets": ["s" * 40],
    }
}


def render(template, context):
    """The rendered text, or "" when the sandbox refuses the template (a pass as well)."""
    try:
        return render_jinja2(template, context)
    except (SecurityError, UndefinedError):
        return ""


def cfg(plugin, key):
    return {"endpoints": ENDPOINTS, "sync_user": "percepxion-sync"}.get(key)


@mock.patch("netbox_lantronix.models.get_plugin_config", cfg)
class TemplateSecretsTest(TestCase):
    def setUp(self):
        w = make_world()
        self.source = w["source"]
        self.device = Device.objects.create(
            name="SLC-A", device_type=w["dtype"], role=w["role"], site=w["site"]
        )
        self.link = DeviceLink.objects.create(
            source=self.source, device=self.device, percepxion_device_id="dev-0001"
        )

    def test_settings_resolve_for_the_plugin(self):
        self.assertEqual(endpoint_settings(self.source)["password"], PASSWORD)
        self.assertTrue(self.source.events_enabled)

    def test_templates_reach_no_credential(self):
        templates = {
            "{{ object.endpoint_config.password }}": {"object": self.source},
            "{{ object.endpoint_config }}": {"object": self.source},
            "{{ object.source.endpoint_config.password }}": {"object": self.link},
            "{{ device.percepxion_link.source.endpoint_config.password }}": {"device": self.device},
            "{{ object.__dict__ }}": {"object": self.source},
            "{{ object.source.__dict__ }}": {"object": self.link},
        }
        for template, context in templates.items():
            with self.subTest(template=template):
                out = render(template, context)
                self.assertNotIn(PASSWORD, out)
                self.assertNotIn("s" * 40, out)
