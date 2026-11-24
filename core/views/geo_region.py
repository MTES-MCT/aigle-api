from common.views.base import BaseViewSetMixin

from core.models.geo_region import GeoRegion
from core.models.geo_zone import GeoZoneType
from core.views.utils.collectivity_scope import scope_by_collectivity
from core.views.utils.collectivity_search import search_collectivities
from core.serializers.geo_region import GeoRegionDetailSerializer, GeoRegionSerializer
from django_filters import FilterSet, CharFilter

from core.utils.filters import UuidInFilter
from core.utils.permissions import AdminRolePermission


class GeoRegionFilter(FilterSet):
    q = CharFilter(method="search")
    # Exact-match resolution of a comma-separated list (raw mode in the admin forms):
    # codes -> entities, and uuids -> entities (to read back their codes).
    codes = CharFilter(method="filter_codes")
    uuids = UuidInFilter(method="filter_uuids")

    class Meta:
        model = GeoRegion
        fields = ["q"]

    def filter_uuids(self, queryset, name, value):
        if not value:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(uuid__in=value)

    def _scope_by_collectivity(self, queryset):
        return scope_by_collectivity(queryset, self.request, GeoZoneType.REGION)

    def filter_codes(self, queryset, name, value):
        codes = [code.strip() for code in value.split(",") if code.strip()]
        if not codes:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(insee_code__in=codes)

    def search(self, queryset, name, value):
        return search_collectivities(
            self._scope_by_collectivity(queryset), value, "insee_code"
        )


class GeoRegionViewSet(BaseViewSetMixin[GeoRegion]):
    filterset_class = GeoRegionFilter
    permission_classes = [AdminRolePermission]

    def get_serializer_class(self):
        if self.action == "retrieve":
            return GeoRegionDetailSerializer

        return GeoRegionSerializer

    def get_queryset(self):
        queryset = GeoRegion.objects.order_by("insee_code")
        return queryset
