import logging
import re

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from netbox.api.viewsets import NetBoxModelViewSet
from netbox.plugins import get_plugin_config
from rest_framework import permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import __version__, filtersets
from ..endpoint_checks import webhook_secrets
from ..jobs import SyncJob, metrics_key, request_sync, sync_is_active, sync_requests
from ..models import (
    CableDrift,
    DeviceLink,
    DeviceTypeOverride,
    LinkStatusChoices,
    ModelRule,
    PercepxionDrift,
    PercepxionSource,
    SlcCheck,
    endpoint_settings,
)
from ..percepxion import metrics
from ..percepxion.events import MAX_BODY, EventRejected, parse, verify
from ..sanitize import safe_id
from ..views import SYNC_PERM, links_for, on_visible_devices
from . import serializers

log = logging.getLogger("netbox_lantronix.events")
MAX_DEVICE_IDS = 500


class CanRunSync(permissions.BasePermission):
    """Signed in, and a write-enabled token if one is used. The sync permission is checked in the
    action itself, so this replaces the model-permission check that maps POST to "add"."""

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        token = request.auth
        return getattr(token, "write_enabled", True) if token is not None else True


class PercepxionSourceViewSet(NetBoxModelViewSet):
    queryset = PercepxionSource.objects.all()
    serializer_class = serializers.PercepxionSourceSerializer
    filterset_class = filtersets.PercepxionSourceFilterSet

    def get_permissions(self):
        if self.action == "sync":
            return [CanRunSync()]
        return super().get_permissions()

    @action(detail=True, methods=["post"])
    def sync(self, request, pk=None):
        """Queue a sync now, as the "Sync now" button does.

        With no body: a full sync. Answers 202 with the job, or 409 when the source is disabled
        or a sync is already queued or running.

        With ``{"device_ids": [...]}`` (Percepxion device IDs): a focused sync of those console
        servers, merged with any focused sync already waiting. Answers 202 even while another
        sync runs; the focused sync runs after it.
        """
        source = get_object_or_404(PercepxionSource.objects.restrict(request.user, "view"), pk=pk)
        if not request.user.has_perm(SYNC_PERM, source):
            return Response(
                {"detail": "You don't have permission to sync this source."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not source.enabled:
            return Response({"detail": "This source is disabled."}, status=status.HTTP_409_CONFLICT)
        data = request.data if isinstance(request.data, dict) else {}
        if "device_ids" in data:
            ids = data["device_ids"]
            if (
                not isinstance(ids, list)
                or not 0 < len(ids) <= MAX_DEVICE_IDS
                or any(safe_id(i) is None for i in ids)
            ):
                return Response(
                    {"detail": f"device_ids must be a list of 1 to {MAX_DEVICE_IDS} device IDs."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queued = request_sync(source, ids, user=request.user)
            return Response(
                {"focused": True, "devices": len(set(ids)), "new_job": queued},
                status=status.HTTP_202_ACCEPTED,
            )
        if sync_is_active(source):
            return Response(
                {"detail": "A sync for this source is already queued or running."},
                status=status.HTTP_409_CONFLICT,
            )
        job = SyncJob.enqueue(instance=source, user=request.user, manual=True)
        return Response(
            {"job": {"id": job.pk, "url": job.get_absolute_url()}}, status=status.HTTP_202_ACCEPTED
        )


class SourceEventsView(APIView):
    """Signed Percepxion events (webhook-payload v1) for one source.

    No NetBox login or token: the HMAC signature, with a secret from the endpoint's
    ``webhook_secrets``, is the authentication. A verified port or device event for this
    source's organization requests a focused sync of that console server."""

    authentication_classes = ()
    permission_classes = (permissions.AllowAny,)
    parser_classes = ()  # the signature covers the raw body, so it is never parsed here

    def post(self, request, pk):
        source = PercepxionSource.objects.filter(pk=pk, enabled=True).first()
        secrets = webhook_secrets(endpoint_settings(source)) if source else []
        if not secrets:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            return Response({"detail": "Bad body length."}, status=status.HTTP_400_BAD_REQUEST)
        body = request.body
        try:
            verify(secrets, request.headers, body)
        except EventRejected as exc:
            log.warning("Event for source %s refused: %s", source.pk, exc)
            return Response({"detail": str(exc)}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            event = parse(body)
        except EventRejected as exc:
            log.warning("Event for source %s refused: %s", source.pk, exc)
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if event is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        if event.organization_id != source.organization_id:
            log.warning("Event for source %s refused: another organization", source.pk)
            return Response(
                {"detail": "Event is for another organization."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if sync_requests(source).seen(event.id):
            return Response(status=status.HTTP_204_NO_CONTENT)
        request_sync(source, [event.device_id])
        return Response({"detail": "Sync requested."}, status=status.HTTP_202_ACCEPTED)


class DeviceLinkViewSet(NetBoxModelViewSet):
    # Links are written by the sync; the API reads and deletes them.
    http_method_names = ["get", "head", "options", "delete"]
    queryset = DeviceLink.objects.all()
    serializer_class = serializers.DeviceLinkSerializer
    filterset_class = filtersets.DeviceLinkFilterSet

    def get_queryset(self):
        return links_for(self.request.user, super().get_queryset())


class ModelRuleViewSet(NetBoxModelViewSet):
    queryset = ModelRule.objects.all()
    serializer_class = serializers.ModelRuleSerializer
    filterset_class = filtersets.ModelRuleFilterSet


class SlcCheckViewSet(NetBoxModelViewSet):
    queryset = SlcCheck.objects.select_related("link", "link__device")
    serializer_class = serializers.SlcCheckSerializer
    filterset_class = filtersets.SlcCheckFilterSet

    def get_queryset(self):
        return on_visible_devices(self.request.user, super().get_queryset(), "link__device")


class DeviceTypeOverrideViewSet(NetBoxModelViewSet):
    queryset = DeviceTypeOverride.objects.all()
    serializer_class = serializers.DeviceTypeOverrideSerializer
    filterset_class = filtersets.DeviceTypeOverrideFilterSet


_PORT_NUMBER = re.compile(r"^Port-0*(\d{1,3})$")


class MetricsView(APIView):
    """Prometheus metrics from what each source's change watch last stored. A scrape never
    calls Percepxion.

    Needs a NetBox token (or session) whose user may view Percepxion sources; only the sources,
    devices, cable drift, Percepxion drift and SLC checks that user may view are reported. A
    console server NetBox has no device for yet is reported with its source. Sources with
    the change watch off have nothing to report and are left out."""

    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        from django.core.cache import cache

        if not request.user.has_perm("netbox_lantronix.view_percepxionsource"):
            return Response(
                {"detail": "Needs permission to view Percepxion sources."},
                status=status.HTTP_403_FORBIDDEN,
            )
        sources = list(
            PercepxionSource.objects.restrict(request.user, "view").filter(
                enabled=True, watch_interval__gt=0
            )
        )
        snaps = cache.get_many([metrics_key(s.pk) for s in sources])
        linked = DeviceLink.objects.filter(source__in=sources)
        hidden = set(
            linked.exclude(pk__in=links_for(request.user, linked)).values_list(
                "percepxion_device_id", flat=True
            )
        )
        stored = [
            (self._without(snaps.get(metrics_key(s.pk)), hidden), 3 * 60 * s.watch_interval)
            for s in sources
        ]
        names = {}
        for snap, _ in stored:
            for device_id, d in ((snap or {}).get("devices") or {}).items():
                names.setdefault(device_id, d.get("name") or device_id)
        fams = metrics.families(
            stored,
            self._drift(request.user, sources, names),
            now=timezone.now().timestamp(),
            version=__version__,
            firmware_targets=get_plugin_config("netbox_lantronix", "firmware_targets") or {},
            percepxion_drift=self._percepxion_drift(request.user, sources, names),
            slc_checks=self._slc_checks(request.user, sources, names),
        )
        return HttpResponse(metrics.render(fams), content_type=metrics.CONTENT_TYPE)

    @staticmethod
    def _without(snap, hidden):
        """The snapshot without the console servers the user may not view."""
        if not snap or not hidden:
            return snap
        out = dict(snap)
        for key in ("devices", "ports"):
            out[key] = {k: v for k, v in (snap.get(key) or {}).items() if k not in hidden}
        return out

    @staticmethod
    def _percepxion_drift(user, sources, names):
        records = (
            on_visible_devices(user, PercepxionDrift.objects.restrict(user, "view"), "link__device")
            .filter(link__source__in=sources, closed__isnull=True)
            .select_related("link", "link__device")
        )
        return [
            metrics.Drift(
                r.link.percepxion_device_id,
                names.get(r.link.percepxion_device_id) or r.link.device.name or "",
                str(r.port_number),
                r.kind,
            )
            for r in records
        ]

    @staticmethod
    def _slc_checks(user, sources, names):
        checks = (
            on_visible_devices(user, SlcCheck.objects.restrict(user, "view"), "link__device")
            .filter(link__source__in=sources, enabled=True)
            .select_related("link", "link__device")
        )
        return [
            metrics.SlcCheck(
                c.link.percepxion_device_id,
                names.get(c.link.percepxion_device_id) or c.link.device.name or "",
                c.status,
                c.last_success.timestamp() if c.last_success else None,
            )
            for c in checks
        ]

    @staticmethod
    def _drift(user, sources, names):
        records = (
            on_visible_devices(user, CableDrift.objects.restrict(user, "view"), "port__device")
            .filter(source__in=sources, closed__isnull=True)
            .select_related("port", "port__device")
        )
        device_pks = {r.port.device_id for r in records}
        pxids = dict(
            DeviceLink.objects.filter(
                device_id__in=device_pks, status=LinkStatusChoices.ACTIVE
            ).values_list("device_id", "percepxion_device_id")
        )
        out = []
        for r in records:
            match = _PORT_NUMBER.match(r.port.name)
            device_id = pxids.get(r.port.device_id, "")
            out.append(
                metrics.Drift(
                    device_id,
                    names.get(device_id) or r.port.device.name or "",
                    match.group(1) if match else r.port.name,
                    r.kind,
                )
            )
        return out
