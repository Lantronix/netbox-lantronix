from core.choices import JobStatusChoices
from django.contrib import messages
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.generic import View
from netbox.views import generic
from utilities.views import register_model_view

from . import filtersets, forms, tables
from .jobs import SYNC_PERM, SyncJob, sync_is_active
from .models import (
    CableDrift,
    DeviceLink,
    DeviceTypeOverride,
    LinkStatusChoices,
    ModelRule,
    PercepxionDrift,
    PercepxionSource,
    SlcCheck,
    SyncFinding,
    endpoint_settings,
)


def links_for(user, queryset=None):
    """Device links whose device the user may view.

    A link shows its device's name, management address and firmware, so a user limited to
    some devices sees only their links.
    """
    from dcim.models import Device

    queryset = DeviceLink.objects.all() if queryset is None else queryset
    return queryset.filter(device__in=Device.objects.restrict(user, "view"))


def on_visible_devices(user, queryset, device):
    """Records whose device (the field path ``device``) the user may view. Like a link, an SLC
    check or a drift record shows its device's name and more."""
    from dcim.models import Device

    return queryset.filter(**{f"{device}__in": Device.objects.restrict(user, "view")})


def current_findings(queryset, sources=None):
    """Findings from each source's last finished full run, so a settled one leaves the list.
    Focused runs record none. A source with no full run on record keeps all its findings."""
    wanted = Q(pk__in=[])
    for source in PercepxionSource.objects.all() if sources is None else sources:
        last_full = (
            SyncJob.get_jobs(source)
            .filter(status=JobStatusChoices.STATUS_COMPLETED, data__has_key="devices")
            .exclude(data__has_key="focus")
            .order_by("-started")
            .first()
        )
        wanted |= Q(source=source, job=last_full) if last_full else Q(source=source)
    return queryset.filter(wanted)


#
# Sources
#


@register_model_view(PercepxionSource, "list", path="", detail=False)
class PercepxionSourceListView(generic.ObjectListView):
    queryset = PercepxionSource.objects.annotate(links__count=Count("links"))
    table = tables.PercepxionSourceTable
    filterset = filtersets.PercepxionSourceFilterSet
    filterset_form = forms.PercepxionSourceFilterForm


@register_model_view(PercepxionSource)
class PercepxionSourceView(generic.ObjectView):
    queryset = PercepxionSource.objects.all()

    def get_extra_context(self, request, instance):
        last_job = SyncJob.get_jobs(instance).exclude(started=None).order_by("-started").first()
        findings = current_findings(SyncFinding.objects.restrict(request.user, "view"), [instance])
        cfg = endpoint_settings(instance) or {}
        findings_table = tables.SyncFindingTable(findings[:200])
        findings_table.configure(request)
        return {
            "last_job": last_job,
            "next_job": SyncJob.get_jobs(instance)
            .filter(started=None)
            .order_by("scheduled")
            .first(),
            "findings_table": findings_table,
            "tls_off": not cfg.get("verify", True),
            "can_sync": request.user.has_perm(SYNC_PERM, instance),
            "events_url": request.build_absolute_uri(
                reverse(
                    "plugins-api:netbox_lantronix-api:percepxionsource-events",
                    kwargs={"pk": instance.pk},
                )
            )
            if instance.events_enabled
            else None,
        }


@register_model_view(PercepxionSource, "add", detail=False)
@register_model_view(PercepxionSource, "edit")
class PercepxionSourceEditView(generic.ObjectEditView):
    queryset = PercepxionSource.objects.all()
    form = forms.PercepxionSourceForm


@register_model_view(PercepxionSource, "delete")
class PercepxionSourceDeleteView(generic.ObjectDeleteView):
    queryset = PercepxionSource.objects.all()


@register_model_view(PercepxionSource, "sync", path="sync")
class PercepxionSourceSyncView(View):
    """POST only: start a sync now."""

    def post(self, request, pk):
        source = get_object_or_404(PercepxionSource.objects.restrict(request.user, "view"), pk=pk)
        if not request.user.has_perm(SYNC_PERM, source):
            messages.error(request, "You don't have permission to sync this source.")
        elif not source.enabled:
            messages.warning(request, "This source is disabled.")
        elif sync_is_active(source):
            messages.warning(request, "A sync for this source is already queued or running.")
        else:
            job = SyncJob.enqueue(instance=source, user=request.user, manual=True)
            messages.success(request, f"Sync queued (job {job.pk}).")
        return redirect(source.get_absolute_url())


#
# Model rules and overrides
#


@register_model_view(ModelRule, "list", path="", detail=False)
class ModelRuleListView(generic.ObjectListView):
    queryset = ModelRule.objects.select_related("source", "device_type")
    table = tables.ModelRuleTable
    filterset = filtersets.ModelRuleFilterSet


@register_model_view(ModelRule)
class ModelRuleView(generic.ObjectView):
    queryset = ModelRule.objects.all()


@register_model_view(ModelRule, "add", detail=False)
@register_model_view(ModelRule, "edit")
class ModelRuleEditView(generic.ObjectEditView):
    queryset = ModelRule.objects.all()
    form = forms.ModelRuleForm


@register_model_view(ModelRule, "delete")
class ModelRuleDeleteView(generic.ObjectDeleteView):
    queryset = ModelRule.objects.all()


@register_model_view(DeviceTypeOverride, "list", path="", detail=False)
class DeviceTypeOverrideListView(generic.ObjectListView):
    queryset = DeviceTypeOverride.objects.select_related("source", "device_type")
    table = tables.DeviceTypeOverrideTable
    filterset = filtersets.DeviceTypeOverrideFilterSet


@register_model_view(DeviceTypeOverride)
class DeviceTypeOverrideView(generic.ObjectView):
    queryset = DeviceTypeOverride.objects.all()


@register_model_view(DeviceTypeOverride, "add", detail=False)
@register_model_view(DeviceTypeOverride, "edit")
class DeviceTypeOverrideEditView(generic.ObjectEditView):
    queryset = DeviceTypeOverride.objects.all()
    form = forms.DeviceTypeOverrideForm


@register_model_view(DeviceTypeOverride, "delete")
class DeviceTypeOverrideDeleteView(generic.ObjectDeleteView):
    queryset = DeviceTypeOverride.objects.all()


#
# Device links
#


@register_model_view(DeviceLink, "list", path="", detail=False)
class DeviceLinkListView(generic.ObjectListView):
    queryset = DeviceLink.objects.select_related("source", "device")
    table = tables.DeviceLinkTable
    filterset = filtersets.DeviceLinkFilterSet

    def get_queryset(self, request):
        return links_for(request.user, super().get_queryset(request))


@register_model_view(DeviceLink)
class DeviceLinkView(generic.ObjectView):
    queryset = DeviceLink.objects.all()

    def get_queryset(self, request):
        return links_for(request.user, super().get_queryset(request))

    def get_extra_context(self, request, instance):
        return {"can_approve": may_approve(request.user, instance)}


@register_model_view(DeviceLink, "delete")
class DeviceLinkDeleteView(generic.ObjectDeleteView):
    queryset = DeviceLink.objects.all()

    def get_queryset(self, request):
        return links_for(request.user, super().get_queryset(request))


def may_approve(user, link) -> bool:
    """Approving lets the sync rename the device and relabel its ports, so it takes the
    approve action on the link and change permission on the device itself."""
    return user.has_perm("netbox_lantronix.approve_devicelink", link) and user.has_perm(
        "dcim.change_device", link.device
    )


@register_model_view(DeviceLink, "approve", path="approve")
class DeviceLinkApproveView(View):
    """POST only: approve a pending adoption."""

    def post(self, request, pk):
        link = get_object_or_404(
            links_for(request.user, DeviceLink.objects.restrict(request.user, "view")), pk=pk
        )
        if not may_approve(request.user, link):
            messages.error(
                request,
                "Approving needs the approve permission on the link and change permission on "
                "the device.",
            )
        elif link.status != LinkStatusChoices.PENDING:
            messages.info(request, "This link is already active.")
        else:
            link.snapshot()
            link.status = LinkStatusChoices.ACTIVE
            link.save()
            messages.success(request, f"Linked {link.device}. The next sync updates it.")
        return redirect(link.get_absolute_url())


#
# Findings
#


@register_model_view(SyncFinding, "list", path="", detail=False)
class SyncFindingListView(generic.ObjectListView):
    queryset = SyncFinding.objects.select_related("source")
    table = tables.SyncFindingTable
    filterset = filtersets.SyncFindingFilterSet
    actions = {}

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        # ?job=<id> shows an earlier run's findings.
        return queryset if request.GET.get("job") else current_findings(queryset)


#
# Cable drift
#


@register_model_view(CableDrift, "list", path="", detail=False)
class CableDriftListView(generic.ObjectListView):
    queryset = CableDrift.objects.select_related("source", "port", "port__device")
    table = tables.CableDriftTable
    filterset = filtersets.CableDriftFilterSet
    actions = {}

    def get_queryset(self, request):
        return on_visible_devices(request.user, super().get_queryset(request), "port__device")


#
# Direct SLC checks
#


class _VisibleChecks:
    def get_queryset(self, request):
        return on_visible_devices(request.user, super().get_queryset(request), "link__device")


@register_model_view(SlcCheck, "list", path="", detail=False)
class SlcCheckListView(_VisibleChecks, generic.ObjectListView):
    queryset = SlcCheck.objects.select_related("link", "link__device")
    table = tables.SlcCheckTable
    filterset = filtersets.SlcCheckFilterSet


@register_model_view(SlcCheck)
class SlcCheckView(_VisibleChecks, generic.ObjectView):
    queryset = SlcCheck.objects.select_related("link", "link__device", "link__source")

    def get_extra_context(self, request, instance):
        drift = PercepxionDrift.objects.restrict(request.user, "view").filter(
            link=instance.link, closed__isnull=True
        )
        return {"open_drift": drift.order_by("port_number")}


@register_model_view(SlcCheck, "add", detail=False)
@register_model_view(SlcCheck, "edit")
class SlcCheckEditView(_VisibleChecks, generic.ObjectEditView):
    queryset = SlcCheck.objects.all()
    form = forms.SlcCheckForm

    def post(self, request, *args, **kwargs):
        # The form can't see the user, so the pin permission is checked on the way in.
        self.form = _pin_guarded_form(request.user)
        return super().post(request, *args, **kwargs)


_PIN_DENIED = "Setting or moving a certificate pin needs the pin_slccheck permission"


def _pin_guarded_form(user):
    from utilities.exceptions import PermissionsViolation

    from .models import may_pin

    class Guarded(forms.SlcCheckForm):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fields["link"].queryset = links_for(
                user, DeviceLink.objects.restrict(user, "view")
            )

        def clean(self):
            data = super().clean()
            if self.pin_change and not may_pin(user, self.instance if self.instance.pk else None):
                from django.core.exceptions import ValidationError

                raise ValidationError(_PIN_DENIED)
            return data

        def save(self, *args, **kwargs):
            obj = super().save(*args, **kwargs)
            # Checked again on the saved object: a constraint such as one site applies to
            # where the check points now. The edit view rolls the save back.
            if self.pin_change and not may_pin(user, obj):
                raise PermissionsViolation(_PIN_DENIED)
            return obj

    return Guarded


@register_model_view(SlcCheck, "delete")
class SlcCheckDeleteView(_VisibleChecks, generic.ObjectDeleteView):
    queryset = SlcCheck.objects.all()


@register_model_view(PercepxionDrift, "list", path="", detail=False)
class PercepxionDriftListView(generic.ObjectListView):
    queryset = PercepxionDrift.objects.select_related("link", "link__device")
    table = tables.PercepxionDriftTable
    filterset = filtersets.PercepxionDriftFilterSet
    actions = {}

    def get_queryset(self, request):
        return on_visible_devices(request.user, super().get_queryset(request), "link__device")
