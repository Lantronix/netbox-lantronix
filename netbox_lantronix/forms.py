from dcim.models import DeviceRole, DeviceType, Site
from django import forms
from netbox.forms import NetBoxModelFilterSetForm, NetBoxModelForm
from netbox.plugins import get_plugin_config
from utilities.forms.fields import DynamicModelChoiceField
from utilities.forms.rendering import FieldSet

from .models import DeviceLink, DeviceTypeOverride, ModelRule, PercepxionSource, SlcCheck
from .percepxion.resolver import resolve_sku
from .percepxion.slccheck import check_pin, pin_display


def _endpoint_choices():
    return [
        (name, name) for name in sorted(get_plugin_config("netbox_lantronix", "endpoints") or {})
    ]


class PercepxionSourceForm(NetBoxModelForm):
    endpoint = forms.ChoiceField(choices=_endpoint_choices)
    site = DynamicModelChoiceField(queryset=Site.objects.all())
    role = DynamicModelChoiceField(queryset=DeviceRole.objects.all())

    fieldsets = (
        FieldSet("name", "endpoint", "organization_id", "enabled", name="Source"),
        FieldSet("site", "role", name="New devices"),
        FieldSet(
            "sync_interval",
            "watch_interval",
            "ssh_base_port",
            "percepxion_link",
            "manage_cables",
            "cable_no_signal_after",
            name="Sync and console",
        ),
        FieldSet("tags", name="Tags"),
    )

    class Meta:
        model = PercepxionSource
        fields = (
            "name",
            "endpoint",
            "organization_id",
            "enabled",
            "site",
            "role",
            "sync_interval",
            "watch_interval",
            "ssh_base_port",
            "percepxion_link",
            "manage_cables",
            "cable_no_signal_after",
            "tags",
        )


class PercepxionSourceFilterForm(NetBoxModelFilterSetForm):
    model = PercepxionSource


class _LantronixTypeField(DynamicModelChoiceField):
    def __init__(self, **kwargs):
        super().__init__(
            queryset=DeviceType.objects.filter(manufacturer__slug="lantronix"),
            query_params={"manufacturer": "lantronix"},
            **kwargs,
        )


class ModelRuleForm(NetBoxModelForm):
    source = DynamicModelChoiceField(queryset=PercepxionSource.objects.all())
    device_type = _LantronixTypeField()

    class Meta:
        model = ModelRule
        fields = ("source", "model", "rj45_ports", "usb_ports", "device_type", "tags")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Opened from an ambiguous-model finding: offer only that signature's candidate types.
        values = self.data or self.initial
        model, rj45, usb = (values.get(k) for k in ("model", "rj45_ports", "usb_ports"))
        candidates = resolve_sku(model, rj45, usb) if model else []
        if candidates:
            field = self.fields["device_type"]
            field.queryset = field.queryset.filter(slug__in=candidates)
            field.widget.add_query_params({"slug": candidates})
            field.help_text = "Candidates for this signature: " + ", ".join(candidates)


class DeviceTypeOverrideForm(NetBoxModelForm):
    source = DynamicModelChoiceField(queryset=PercepxionSource.objects.all())
    device_type = _LantronixTypeField()

    class Meta:
        model = DeviceTypeOverride
        fields = ("source", "percepxion_device_id", "device_type", "tags")


class SlcCheckForm(NetBoxModelForm):
    link = DynamicModelChoiceField(queryset=DeviceLink.objects.all(), label="Console server link")
    # Longer than the stored 64 hex digits: colons and an "SHA256 Fingerprint=" prefix are
    # accepted and removed.
    cert_sha256 = forms.CharField(
        required=False,
        max_length=200,
        label="Certificate SHA-256",
        help_text="Fingerprint of the SLC's HTTPS certificate, with or without colons. "
        "No login is sent until it matches",
    )
    trust_offered = forms.BooleanField(
        required=False,
        label="Pin the offered certificate",
        help_text="Compare the fingerprint below with the SLC's own certificate first",
    )

    # The fingerprint the admin was shown. Pinned only if it is still the one on record, so a
    # check that records another fingerprint while the form is open can't swap it in.
    offered_seen = forms.CharField(required=False, widget=forms.HiddenInput)

    fieldsets = (
        FieldSet(
            "link", "enabled", "cert_sha256", "trust_offered", "offered_seen", name="Direct check"
        ),
    )

    class Meta:
        model = SlcCheck
        fields = ("link", "enabled", "cert_sha256", "tags")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._prior = self.instance.pin_state()
        self._pinned = self._prior[2]
        self.pin_change = False
        offered = getattr(self.instance, "offered_sha256", "")
        if offered and self.instance.pk:
            self.fields["trust_offered"].help_text = (
                f"The SLC at {self.instance.offered_address or 'an unknown address'} offered "
                f"{pin_display(offered)} on the last check. "
                + self.fields["trust_offered"].help_text
            )
            self.fields["offered_seen"].initial = offered
        else:
            del self.fields["trust_offered"]
            del self.fields["offered_seen"]

    def clean_cert_sha256(self):
        value = self.cleaned_data.get("cert_sha256") or ""
        if not value.strip():
            return ""
        try:
            return check_pin(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from None

    def clean(self):
        super().clean()
        if self.cleaned_data.get("trust_offered"):
            seen = self.cleaned_data.get("offered_seen") or ""
            if not seen or seen != self.instance.offered_sha256:
                raise forms.ValidationError(
                    "The SLC offered a different certificate since this page loaded. "
                    "Compare the new fingerprint, then pin it."
                )
            try:
                self.cleaned_data["cert_sha256"] = check_pin(seen)
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from None
            # The address the fingerprint was read from, not wherever the device points now.
            self._pinned = self.instance.offered_address
            self.pin_change = True
        else:
            cert = self.cleaned_data.get("cert_sha256") or ""
            self._pinned = SlcCheck.pinned_after(self._prior, cert, self.cleaned_data.get("link"))
            self.pin_change = SlcCheck.is_pin_change(self._prior, cert, self._pinned)
        return self.cleaned_data

    def save(self, *args, **kwargs):
        self.instance.pinned_address = self._pinned
        return super().save(*args, **kwargs)
