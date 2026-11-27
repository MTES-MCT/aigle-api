from common.views.base import BaseViewSetMixin
from rest_framework.decorators import action

from core.models.geo_department import GeoDepartment
from core.models.geo_zone import GeoZoneType
from core.views.utils.collectivity_scope import scope_by_collectivity
from core.views.utils.collectivity_search import search_collectivities
from core.views.utils.type_change_rates import stored_type_change_rates
from core.serializers.geo_department import (
    GeoDepartmentDetailSerializer,
    GeoDepartmentSerializer,
)
from django_filters import FilterSet, CharFilter

from core.utils.filters import UuidInFilter
from core.utils.permissions import AdminRolePermission, SuperAdminRolePermission


class GeoDepartmentFilter(FilterSet):
    q = CharFilter(method="search")
    # Exact-match resolution of a comma-separated list (raw mode in the admin forms):
    # codes -> entities, and uuids -> entities (to read back their codes).
    codes = CharFilter(method="filter_codes")
    uuids = UuidInFilter(method="filter_uuids")
    regionsUuids = UuidInFilter(method="filter_regions")

    class Meta:
        model = GeoDepartment
        fields = ["q"]

    def filter_regions(self, queryset, name, value):
        return self._scope_by_collectivity(queryset).filter(region__uuid__in=value)

    def filter_uuids(self, queryset, name, value):
        if not value:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(uuid__in=value)

    def _scope_by_collectivity(self, queryset):
        return scope_by_collectivity(queryset, self.request, GeoZoneType.DEPARTMENT)

    def filter_codes(self, queryset, name, value):
        codes = [code.strip() for code in value.split(",") if code.strip()]
        if not codes:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(insee_code__in=codes)

    def search(self, queryset, name, value):
        return search_collectivities(
            self._scope_by_collectivity(queryset), value, "insee_code"
        )


class GeoDepartmentViewSet(BaseViewSetMixin[GeoDepartment]):
    filterset_class = GeoDepartmentFilter
    permission_classes = [AdminRolePermission]

    def get_serializer_class(self):
        if self.action == "retrieve":
            return GeoDepartmentDetailSerializer

        return GeoDepartmentSerializer

    def get_queryset(self):
        queryset = GeoDepartment.objects.order_by("insee_code")
        return queryset

    @action(
        methods=["get"],
        detail=False,
        url_path="type-change-rates",
        permission_classes=[SuperAdminRolePermission],
    )
    def type_change_rates(self, request):
        """Per collectivity of the filtered list: the type changes stored for its communes
        by compute_detection_type_overlaps, added up."""
        return stored_type_change_rates(
            self.filter_queryset(self.get_queryset()), "department_id"
        )
