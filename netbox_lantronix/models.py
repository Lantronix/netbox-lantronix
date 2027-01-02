from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils.http import urlencode
from netbox.models import NetBoxModel
from netbox.models.features import JobsMixin
from netbox.plugins import get_plugin_config
from utilities.choices import ChoiceSet
from utilities.querysets import RestrictedQuerySet

from .endpoint_checks import organization_allowed, webhook_secrets
from .percepxion.cabling import parse_remove_after


class LinkStatusChoices(ChoiceSet):
    ACTIVE = "active"
    PENDING = "pending"

    CHOICES = (
        (ACTIVE, "Active", "green"),
        (PENDING, "Pending approval", "orange"),
    )


class TypeSourceChoices(ChoiceSet):
    OVERRIDE = "override"
    SYSCONFIG = "sysconfig"
    RULE = "rule"
    PORTS = "ports"

    CHOICES = (
        (OVERRIDE, "Device override"),
        (SYSCONFIG, "show sysconfig"),
        (RULE, "Model rule"),
        (PORTS, "Port counts"),
    )


class FindingKindChoices(ChoiceSet):
    CONFLICT = "conflict"
    AMBIGUOUS_MODEL = "ambiguous_model"
    NO_DEVICE_TYPE = "no_device_type"
    ADOPTION_PENDING = "adoption_pending"
    REJECTED_NAME = "rejected_name"
    OUT_OF_ORG = "out_of_org"
    MISSING = "missing"
    DUPLICATE_NAME = "duplicate_name"
    ATTACHED_UNMATCHED = "attached_unmatched"
    ATTACHED_AMBIGUOUS = "attached_ambiguous"
    CONSOLE_PORT_UNCLEAR = "console_port_unclear"
    CONSOLE_PORT_CABLED_ELSEWHERE = "console_port_cabled_elsewhere"
    PORT_CABLED_ELSEWHERE = "port_cabled_elsewhere"
    DUPLICATE_ATTACHMENT = "duplicate_attachment"
    HOSTNAME_ONLY_MATCH = "hostname_only_match"
    STILL_REPORTED_ELSEWHERE = "still_reported_elsewhere"
    CABLED_NO_SIGNAL = "cabled_no_signal"

    CHOICES = (
        (CONFLICT, "Conflict", "red"),
        (AMBIGUOUS_MODEL, "Ambiguous model", "orange"),
        (NO_DEVICE_TYPE, "No device type", "orange"),
        (ADOPTION_PENDING, "Adoption pending", "blue"),
        (REJECTED_NAME, "Rejected name", "red"),
        (OUT_OF_ORG, "Outside organization", "gray"),
        (MISSING, "Missing from Percepxion", "yellow"),
        (DUPLICATE_NAME, "Duplicate name", "red"),
        (ATTACHED_UNMATCHED, "Attached device not in NetBox", "yellow"),
        (ATTACHED_AMBIGUOUS, "Attached device ambiguous", "orange"),
        (CONSOLE_PORT_UNCLEAR, "Console port unclear", "orange"),
        (CONSOLE_PORT_CABLED_ELSEWHERE, "Console port cabled elsewhere", "orange"),
        (PORT_CABLED_ELSEWHERE, "SLC port cabled to a non-console port", "gray"),
        (DUPLICATE_ATTACHMENT, "Device reported on two ports", "red"),
        (HOSTNAME_ONLY_MATCH, "Matched on hostname only", "yellow"),
        (STILL_REPORTED_ELSEWHERE, "Old port not Disconnected", "yellow"),
        (CABLED_NO_SIGNAL, "Cabled, no signal", "gray"),
    )


class PercepxionSource(JobsMixin, NetBoxModel):
    """One Percepxion tenant connection. Credentials live in plugin config, never here."""

    name = models.CharField(max_length=100, unique=True)
    endpoint = models.CharField(
        max_length=100,
        help_text="Name of an endpoint in PLUGINS_CONFIG['netbox_lantronix']['endpoints']",
    )
    organization_id = models.CharField(max_length=64, verbose_name="Percepxion organization ID")
    site = models.ForeignKey(to="dcim.Site", on_delete=models.PROTECT, related_name="+")
    role = models.ForeignKey(to="dcim.DeviceRole", on_delete=models.PROTECT, related_name="+")
    sync_interval = models.PositiveIntegerField(
        default=60, help_text="Minutes between scheduled syncs; 0 disables the schedule"
    )
    ssh_base_port = models.PositiveIntegerField(
        default=3000, validators=[MinValueValidator(1), MaxValueValidator(65000)]
    )
    percepxion_link = models.BooleanField(default=False, verbose_name="Show 'Open in Percepxion'")
    manage_cables = models.BooleanField(
        default=False,
        verbose_name="Manage console cables",
        help_text="Create and delete console cables on this source's SLC ports to match what "
        "each SLC reports. Percepxion becomes the source of truth for those cables.",
    )
    cable_no_signal_after = models.CharField(
        max_length=32,
        default="0",
        verbose_name="Remove cable after no signal for",
        help_text="How long a console cable stays in NetBox after its SLC port loses signal, "
        "in days, hours and minutes: 2d, 4h, 15m or 1d 6h. 0 removes it at the next sync; never "
        "keeps it. A device that is powered off looks the same as a cable that was pulled.",
    )
    watch_interval = models.PositiveIntegerField(
        default=0,
        verbose_name="Change watch interval",
        help_text="Minutes between port-state checks that sync only the SLCs whose ports "
        "changed; 0 turns the watch off. Each check reads every linked SLC's port state.",
    )
    enabled = models.BooleanField(default=True)
    backoff_until = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ("name",)
        verbose_name = "Percepxion source"
        # NetBox resolves "<action>_<model>"; grant action "sync" in an object permission.
        permissions = (("sync_percepxionsource", "Can run a Percepxion sync"),)

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("plugins:netbox_lantronix:percepxionsource", args=[self.pk])

    def clean(self):
        super().clean()
        endpoints = get_plugin_config("netbox_lantronix", "endpoints") or {}
        if self.endpoint not in endpoints:
            raise ValidationError(
                {"endpoint": "No endpoint with this name in plugin configuration."}
            )
        if not organization_allowed(endpoints[self.endpoint], self.organization_id):
            raise ValidationError(
                {"organization_id": "This endpoint isn't configured to sync that organization."}
            )
        if self.sync_interval and self.sync_interval < 5:
            raise ValidationError({"sync_interval": "Use 0 (off) or at least 5 minutes."})
        try:
            parse_remove_after(self.cable_no_signal_after)
        except ValueError as exc:
            raise ValidationError({"cable_no_signal_after": f"{exc}."}) from None
        self.cable_no_signal_after = self.cable_no_signal_after.strip().lower()
        if self.watch_interval > 60:
            raise ValidationError({"watch_interval": "Use 0 (off) or 1 to 60 minutes."})

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # A save through the UI or API keeps the schedule only if that user may sync this
        # source; otherwise scheduled runs are suspended. Saves outside a request
        # (shell, migrations) leave the schedule alone.
        from netbox.context import current_request

        from .jobs import apply_schedule_for

        request = current_request.get()
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            apply_schedule_for(self, user)

    @property
    def events_enabled(self) -> bool:
        """True when the endpoint has webhook secrets, so the events URL accepts deliveries."""
        return bool(webhook_secrets(endpoint_settings(self)))


def endpoint_settings(source):
    """The source's endpoint settings from plugin configuration, credentials included, or None.

    A function, not a model attribute: NetBox renders export templates, config templates,
    custom links and webhooks against model objects, and anything reachable from a source
    (or a device's percepxion_link) is readable from those templates. Keep it that way.
    """
    if source is None:
        return None
    return (get_plugin_config("netbox_lantronix", "endpoints") or {}).get(source.endpoint)


class DeviceLink(NetBoxModel):
    """Authoritative tie between a NetBox device and a Percepxion device ID."""

    source = models.ForeignKey(PercepxionSource, on_delete=models.PROTECT, related_name="links")
    device = models.OneToOneField(
        to="dcim.Device", on_delete=models.CASCADE, related_name="percepxion_link"
    )
    percepxion_device_id = models.CharField(max_length=64)
    status = models.CharField(
        max_length=20, choices=LinkStatusChoices, default=LinkStatusChoices.ACTIVE
    )
    type_source = models.CharField(max_length=20, choices=TypeSourceChoices, blank=True)
    mgmt_ip = models.CharField(
        max_length=64,
        blank=True,
        verbose_name="Management IP (Percepxion)",
        help_text="Reported by Percepxion; used for Open console when the device has no primary IP",
    )
    firmware_version = models.CharField(
        max_length=32,
        blank=True,
        verbose_name="Firmware version (Percepxion)",
        help_text="Running firmware reported by Percepxion",
    )
    ssh_ports = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Console SSH ports",
        help_text="SSH TCP port of each device port, from the unit's configuration in "
        "Percepxion. 0: SSH to the port is off. Empty: not read; the source's base port is used.",
    )
    last_seen = models.DateTimeField(null=True, blank=True)
    # Cable management's clock: SLC port primary key -> when a sync first saw that port cabled
    # with no signal (ISO 8601).
    no_signal = models.JSONField(default=dict, blank=True, editable=False)

    class Meta:
        ordering = ("source", "device")
        constraints = (
            models.UniqueConstraint(
                fields=("source", "percepxion_device_id"), name="%(app_label)s_link_unique_pxid"
            ),
        )
        permissions = (("approve_devicelink", "Can approve a pending device adoption"),)

    def __str__(self):
        return f"{self.device} ({self.percepxion_device_id})"

    def get_absolute_url(self):
        return reverse("plugins:netbox_lantronix:devicelink", args=[self.pk])

    @property
    def ssh_ports_origin(self):
        """Where the Open console links for this unit get their TCP ports."""
        if self.ssh_ports:
            return f"Unit configuration ({len(self.ssh_ports)} ports)"
        return "Source base port"

    def get_status_color(self):
        return LinkStatusChoices.colors.get(self.status)


class DeviceTypeOverride(NetBoxModel):
    source = models.ForeignKey(PercepxionSource, on_delete=models.CASCADE, related_name="overrides")
    percepxion_device_id = models.CharField(max_length=64)
    device_type = models.ForeignKey(
        to="dcim.DeviceType", on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ("source", "percepxion_device_id")
        constraints = (
            models.UniqueConstraint(
                fields=("source", "percepxion_device_id"),
                name="%(app_label)s_override_unique_pxid",
            ),
        )

    def __str__(self):
        return f"{self.percepxion_device_id} -> {self.device_type}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_lantronix:devicetypeoverride", args=[self.pk])

    def clean(self):
        super().clean()
        if self.device_type_id and self.device_type.manufacturer.slug != "lantronix":
            raise ValidationError({"device_type": "Must be a Lantronix device type."})


class ModelRule(NetBoxModel):
    """Per-source answer for a hardware signature Percepxion can't resolve on its own."""

    source = models.ForeignKey(PercepxionSource, on_delete=models.CASCADE, related_name="rules")
    model = models.CharField(
        max_length=32, help_text="Model as Percepxion reports it, e.g. SLC9016"
    )
    rj45_ports = models.PositiveIntegerField()
    usb_ports = models.PositiveIntegerField()
    device_type = models.ForeignKey(
        to="dcim.DeviceType", on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ("source", "model", "rj45_ports", "usb_ports")
        constraints = (
            models.UniqueConstraint(
                fields=("source", "model", "rj45_ports", "usb_ports"),
                name="%(app_label)s_rule_unique_signature",
            ),
        )

    def __str__(self):
        return f"{self.model} {self.rj45_ports}/{self.usb_ports} -> {self.device_type}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_lantronix:modelrule", args=[self.pk])

    def clean(self):
        super().clean()
        from .percepxion.resolver import resolve_sku

        if self.model:
            candidates = resolve_sku(self.model, self.rj45_ports, self.usb_ports)
            if not candidates:
                raise ValidationError(
                    {"model": "No Lantronix device type matches this model and port counts."}
                )
            if self.device_type_id and self.device_type.slug not in candidates:
                raise ValidationError(
                    {"device_type": f"Not a candidate for this signature: {', '.join(candidates)}"}
                )


class SyncFinding(models.Model):
    """A reported item from one run. Plain model: not change-logged, pruned by the job."""

    source = models.ForeignKey(PercepxionSource, on_delete=models.CASCADE, related_name="findings")
    job = models.ForeignKey(
        to="core.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created = models.DateTimeField(auto_now_add=True)
    kind = models.CharField(max_length=30, choices=FindingKindChoices)
    device_name = models.CharField(max_length=64)
    percepxion_device_id = models.CharField(max_length=64, blank=True)
    detail = models.CharField(max_length=500, blank=True)
    # Hardware signature of an ambiguous model, so the UI can offer "Create rule".
    model = models.CharField(max_length=32, blank=True)
    rj45_ports = models.PositiveIntegerField(null=True, blank=True)
    usb_ports = models.PositiveIntegerField(null=True, blank=True)

    objects = RestrictedQuerySet.as_manager()

    def rule_add_query(self):
        """Query string that pre-fills the model rule form, or "" when there's no signature."""
        if not self.model or self.rj45_ports is None or self.usb_ports is None:
            return ""
        return urlencode(
            {
                "source": self.source_id,
                "model": self.model,
                "rj45_ports": self.rj45_ports,
                "usb_ports": self.usb_ports,
                "return_url": self.source.get_absolute_url(),
            }
        )

    def override_add_query(self):
        if not self.percepxion_device_id:
            return ""
        return urlencode(
            {
                "source": self.source_id,
                "percepxion_device_id": self.percepxion_device_id,
                "return_url": self.source.get_absolute_url(),
            }
        )

    class Meta:
        ordering = ("-created", "kind", "device_name")

    def __str__(self):
        return f"{self.get_kind_display()}: {self.device_name}"

    def get_kind_color(self):
        return FindingKindChoices.colors.get(self.kind)


class DriftKindChoices(ChoiceSet):
    DISCONNECTED = "disconnected"
    NOT_RECORDED = "not_recorded"
    DIFFERENT_DEVICE = "different_device"

    CHOICES = (
        (DISCONNECTED, "Cabled, SLC reports Disconnected", "orange"),
        (NOT_RECORDED, "Device reported, no cable", "blue"),
        (DIFFERENT_DEVICE, "Cabled to a different device", "red"),
    )


class CableDrift(models.Model):
    """A console server port where NetBox's cable and the SLC's report disagree.

    One open record per port. A sync that sees the port agree again closes it; a port the sync
    didn't observe (its SLC offline, a partial read) keeps its record as it was. Plain model:
    the open and close times are the history, so it isn't change-logged."""

    source = models.ForeignKey(PercepxionSource, on_delete=models.CASCADE, related_name="drift")
    port = models.ForeignKey(
        to="dcim.ConsoleServerPort", on_delete=models.CASCADE, related_name="+"
    )
    kind = models.CharField(max_length=30, choices=DriftKindChoices)
    recorded = models.CharField(max_length=200, blank=True)
    reported = models.CharField(max_length=200, blank=True)
    opened = models.DateTimeField()
    last_seen = models.DateTimeField()
    closed = models.DateTimeField(null=True, blank=True)

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ("-opened",)
        constraints = (
            models.UniqueConstraint(
                fields=("port",),
                condition=models.Q(closed__isnull=True),
                name="netbox_lantronix_cabledrift_one_open_per_port",
            ),
        )

    def __str__(self):
        return f"{self.get_kind_display()}: {self.port}"

    def get_kind_color(self):
        return DriftKindChoices.colors.get(self.kind)

    @property
    def duration(self):
        """How long the drift lasted, or has lasted so far."""
        from django.utils import timezone

        return (self.closed or timezone.now()) - self.opened


class PortFacts(NetBoxModel):
    """Attached-device facts Percepxion reports for one console server port."""

    port = models.OneToOneField(
        to="dcim.ConsoleServerPort", on_delete=models.CASCADE, related_name="percepxion_facts"
    )
    make = models.CharField(max_length=100, blank=True)
    model = models.CharField(max_length=100, blank=True)
    serial = models.CharField(max_length=100, blank=True)
    os = models.CharField(max_length=100, blank=True)
    os_version = models.CharField(max_length=100, blank=True)
    # Discovery state from the telemetry view; attached=False keeps the facts above as the
    # last device seen on the port.
    state = models.CharField(max_length=30, blank=True)
    attached = models.BooleanField(default=True)
    last_reported = models.DateTimeField()

    class Meta:
        ordering = ("port",)
        verbose_name_plural = "port facts"

    def __str__(self):
        return f"{self.port}: {self.make} {self.model}".strip()

    def get_absolute_url(self):
        return self.port.get_absolute_url()


class SlcCheckStatusChoices(ChoiceSet):
    OK = "ok"
    UNREACHABLE = "unreachable"
    PIN_MISMATCH = "pin_mismatch"
    AWAITING_PIN = "awaiting_pin"
    ADDRESS_CHANGED = "address_changed"
    LOGIN_FAILED = "login_failed"
    READ_REFUSED = "read_refused"
    BAD_RESPONSE = "bad_response"
    NO_ADDRESS = "no_address"
    NO_LOGIN = "no_login"
    PERCEPXION_OFFLINE = "percepxion_offline"

    CHOICES = (
        (OK, "Compared", "green"),
        (UNREACHABLE, "Unreachable", "red"),
        (PIN_MISMATCH, "Certificate doesn't match the pin", "red"),
        (AWAITING_PIN, "Waiting for a certificate pin", "orange"),
        (ADDRESS_CHANGED, "Address changed since pinning", "red"),
        (LOGIN_FAILED, "SLC refused the login", "red"),
        (READ_REFUSED, "SLC refused the port read", "red"),
        (BAD_RESPONSE, "Unexpected SLC answer", "red"),
        (NO_ADDRESS, "No usable address", "orange"),
        (NO_LOGIN, "No SLC login configured", "orange"),
        (PERCEPXION_OFFLINE, "Skipped: Percepxion has no current ports", "gray"),
    )


class SlcCheck(NetBoxModel):
    """Opt-in direct check of one SLC: the change watch reads its ports from the SLC itself and
    compares them with Percepxion's. Turning it on and pinning the certificate are change-logged;
    the check's own results are written without a change record."""

    link = models.OneToOneField(DeviceLink, on_delete=models.CASCADE, related_name="slc_check")
    enabled = models.BooleanField(default=True)
    cert_sha256 = models.CharField(
        max_length=64,
        blank=True,
        verbose_name="Certificate SHA-256",
        help_text="Fingerprint of the SLC's HTTPS certificate. No login is sent until it matches",
    )
    # The address the pin was set for. A check at any other address sends no login.
    pinned_address = models.CharField(max_length=64, blank=True, editable=False)
    # Results of the last check, written by the change watch.
    status = models.CharField(max_length=30, choices=SlcCheckStatusChoices, blank=True)
    message = models.CharField(max_length=300, blank=True)
    offered_sha256 = models.CharField(max_length=64, blank=True)
    offered_address = models.CharField(max_length=64, blank=True)
    checked = models.DateTimeField(null=True, blank=True)
    last_success = models.DateTimeField(null=True, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    pending = models.JSONField(default=dict, blank=True)

    RESULT_FIELDS = (
        "status",
        "message",
        "offered_sha256",
        "offered_address",
        "checked",
        "last_success",
        "warnings",
        "pending",
    )

    class Meta:
        ordering = ("link__device__name",)
        verbose_name = "SLC check"
        # Setting a pin decides where the SLC login may be sent, so it is its own right,
        # separate from turning a check on or off.
        permissions = (("pin_slccheck", "Can pin an SLC check's certificate"),)

    def __str__(self):
        return f"SLC check: {self.link.device}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_lantronix:slccheck", args=[self.pk])

    def get_status_color(self):
        return SlcCheckStatusChoices.colors.get(self.status)

    @property
    def pin_display(self):
        from .percepxion.slccheck import pin_display

        return pin_display(self.cert_sha256)

    @property
    def offered_display(self):
        from .percepxion.slccheck import pin_display

        return pin_display(self.offered_sha256)

    def pin_state(self) -> tuple:
        """(pin, link pk, pinned address) as stored, for comparing a save against."""
        if not self.pk:
            return ("", None, "")
        return (self.cert_sha256, self.link_id, self.pinned_address)

    @staticmethod
    def pinned_after(prior: tuple, cert: str, link) -> str:
        """The address a save leaves the pin bound to. The binding moves only when the pin or
        the link changes; saving the same values again never re-binds it to a new address."""
        from .slc_checks import address

        if not cert:
            return ""
        if cert == prior[0] and link is not None and link.pk == prior[1]:
            return prior[2]
        return address(link) if link is not None else ""

    @staticmethod
    def is_pin_change(prior: tuple, cert: str, pinned_address: str) -> bool:
        """Whether a save sets a pin or moves its address (needs ``pin_slccheck``). Clearing a
        pin needs no more than change: with no pin, no login is sent."""
        return bool(cert) and (cert, pinned_address) != (prior[0], prior[2])

    def bind_pin(self):
        """Tie the pin to the SLC's current address, or clear the address with the pin."""
        from .slc_checks import address

        self.pinned_address = address(self.link) if self.cert_sha256 else ""

    def record(self, **values):
        """Store check results without a change record or touching the settings."""
        unknown = set(values) - set(self.RESULT_FIELDS)
        if unknown:
            raise ValueError(f"Not a result field: {sorted(unknown)}")
        SlcCheck.objects.filter(pk=self.pk).update(**values)
        for key, value in values.items():
            setattr(self, key, value)


def may_pin(user, check=None) -> bool:
    """``pin_slccheck`` for this check, object-permission constraints included."""
    if not user.has_perm("netbox_lantronix.pin_slccheck"):
        return False
    if check is None or not check.pk:
        return True
    return SlcCheck.objects.restrict(user, "pin").filter(pk=check.pk).exists()


class PercepxionDriftKindChoices(ChoiceSet):
    STATE = "state"
    DEVICE = "device"

    CHOICES = (
        (STATE, "Different state", "orange"),
        (DEVICE, "Different device", "red"),
    )


class PercepxionDrift(models.Model):
    """A port where Percepxion's state and the SLC's own report disagreed on two checks in a row.

    One open record per SLC port. A check that compares the port and finds agreement closes it;
    a check that couldn't read the SLC leaves it as it was. Plain model, like CableDrift."""

    link = models.ForeignKey(DeviceLink, on_delete=models.CASCADE, related_name="percepxion_drift")
    port_number = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=20, choices=PercepxionDriftKindChoices)
    percepxion = models.CharField(max_length=100, blank=True)
    slc = models.CharField(max_length=100, blank=True)
    opened = models.DateTimeField()
    last_seen = models.DateTimeField()
    closed = models.DateTimeField(null=True, blank=True)

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ("-opened",)
        constraints = (
            models.UniqueConstraint(
                fields=("link", "port_number"),
                condition=models.Q(closed__isnull=True),
                name="netbox_lantronix_percepxiondrift_one_open_per_port",
            ),
        )

    def __str__(self):
        return f"{self.get_kind_display()}: {self.link.device} port {self.port_number}"

    def get_kind_color(self):
        return PercepxionDriftKindChoices.colors.get(self.kind)

    @property
    def duration(self):
        from django.utils import timezone

        return (self.closed or timezone.now()) - self.opened
