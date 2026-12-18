import django_filters
from django.db.models import Q
from netbox.filtersets import NetBoxModelFilterSet

from .models import (
    CableDrift,
    DeviceLink,
    DeviceTypeOverride,
    DriftKindChoices,
    FindingKindChoices,
    ModelRule,
    PercepxionDrift,
    PercepxionDriftKindChoices,
    PercepxionSource,
    SlcCheck,
    SlcCheckStatusChoices,
    SyncFinding,
)


class PercepxionSourceFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = PercepxionSource
        fields = ("id", "name", "endpoint", "organization_id", "site", "role", "enabled")

    def search(self, queryset, name, value):
        return queryset.filter(Q(name__icontains=value) | Q(endpoint__icontains=value))


class DeviceLinkFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = DeviceLink
        fields = ("id", "source", "device", "percepxion_device_id", "status", "type_source")

    def search(self, queryset, name, value):
        return queryset.filter(
            Q(device__name__icontains=value) | Q(percepxion_device_id__icontains=value)
        )


class ModelRuleFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = ModelRule
        fields = ("id", "source", "model", "rj45_ports", "usb_ports", "device_type")

    def search(self, queryset, name, value):
        return queryset.filter(model__icontains=value)


class DeviceTypeOverrideFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = DeviceTypeOverride
        fields = ("id", "source", "percepxion_device_id", "device_type")

    def search(self, queryset, name, value):
        return queryset.filter(percepxion_device_id__icontains=value)


class SyncFindingFilterSet(django_filters.FilterSet):
    q = django_filters.CharFilter(method="search")
    kind = django_filters.MultipleChoiceFilter(choices=FindingKindChoices)

    class Meta:
        model = SyncFinding
        fields = ("id", "source", "kind", "job")

    def search(self, queryset, name, value):
        return queryset.filter(Q(device_name__icontains=value) | Q(detail__icontains=value))


class CableDriftFilterSet(django_filters.FilterSet):
    q = django_filters.CharFilter(method="search")
    kind = django_filters.MultipleChoiceFilter(choices=DriftKindChoices)
    is_open = django_filters.BooleanFilter(field_name="closed", lookup_expr="isnull", label="Open")
    device_id = django_filters.NumberFilter(field_name="port__device_id")

    class Meta:
        model = CableDrift
        fields = ("id", "source", "kind", "port")

    def search(self, queryset, name, value):
        return queryset.filter(
            Q(port__device__name__icontains=value)
            | Q(recorded__icontains=value)
            | Q(reported__icontains=value)
        )


class SlcCheckFilterSet(NetBoxModelFilterSet):
    status = django_filters.MultipleChoiceFilter(choices=SlcCheckStatusChoices)
    device_id = django_filters.NumberFilter(field_name="link__device_id")

    class Meta:
        model = SlcCheck
        fields = ("id", "link", "enabled", "status")

    def search(self, queryset, name, value):
        return queryset.filter(Q(link__device__name__icontains=value) | Q(message__icontains=value))


class PercepxionDriftFilterSet(django_filters.FilterSet):
    q = django_filters.CharFilter(method="search")
    kind = django_filters.MultipleChoiceFilter(choices=PercepxionDriftKindChoices)
    is_open = django_filters.BooleanFilter(field_name="closed", lookup_expr="isnull", label="Open")
    device_id = django_filters.NumberFilter(field_name="link__device_id")

    class Meta:
        model = PercepxionDrift
        fields = ("id", "link", "kind", "port_number")

    def search(self, queryset, name, value):
        return queryset.filter(
            Q(link__device__name__icontains=value)
            | Q(percepxion__icontains=value)
            | Q(slc__icontains=value)
        )
