from common.views.base import BaseViewSetMixin
from django.contrib.gis.geos import Point
from django_filters import FilterSet, CharFilter, NumberFilter
from rest_framework.decorators import action
from rest_framework.response import Response

from core.constants.detection import TYPE_CHANGE_RATES_MAX_COMMUNES
from core.constants.geo import SRID
from core.services.detection_type_overlap import DetectionTypeOverlapService
from core.utils.permissions import SuperAdminRolePermission

from core.utils.filters import UuidInFilter
from core.views.utils.collectivity_scope import scope_by_collectivity
from core.views.utils.collectivity_search import search_collectivities

from core.models.geo_commune import GeoCommune
from core.models.geo_zone import GeoZoneType
from core.serializers.geo_commune import (
    GeoCommuneDetailSerializer,
    GeoCommuneSerializer,
)


class GeoCommuneFilter(FilterSet):
    q = CharFilter(method="search")
    # Exact-match resolution of a comma-separated list (raw mode in the admin forms):
    # codes -> entities, and uuids -> entities (to read back their codes).
    codes = CharFilter(method="filter_codes")
    uuids = UuidInFilter(method="filter_uuids")
    regionsUuids = UuidInFilter(method="filter_regions")
    departmentsUuids = UuidInFilter(method="filter_departments")
    epcisUuids = UuidInFilter(method="filter_epcis")
    # The commune holding a point (the map's address search), applied once both are given.
    lng = NumberFilter(method="pass_")
    lat = NumberFilter(method="pass_")

    class Meta:
        model = GeoCommune
        fields = ["q"]

    def pass_(self, queryset, name, value):
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        lng = self.form.cleaned_data.get("lng")
        lat = self.form.cleaned_data.get("lat")

        if lng is None or lat is None:
            return queryset

        return self._scope_by_collectivity(queryset).filter(
            geometry__intersects=Point(float(lng), float(lat), srid=SRID)
        )

    def filter_regions(self, queryset, name, value):
        return self._scope_by_collectivity(queryset).filter(
            department__region__uuid__in=value
        )

    def filter_departments(self, queryset, name, value):
        return self._scope_by_collectivity(queryset).filter(department__uuid__in=value)

    def filter_epcis(self, queryset, name, value):
        return self._scope_by_collectivity(queryset).filter(epci__uuid__in=value)

    def filter_uuids(self, queryset, name, value):
        if not value:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(uuid__in=value)

    def _scope_by_collectivity(self, queryset):
        return scope_by_collectivity(queryset, self.request, GeoZoneType.COMMUNE)

    def filter_codes(self, queryset, name, value):
        codes = [code.strip() for code in value.split(",") if code.strip()]
        if not codes:
            return queryset.none()
        return self._scope_by_collectivity(queryset).filter(iso_code__in=codes)

    def search(self, queryset, name, value):
        return search_collectivities(
            self._scope_by_collectivity(queryset), value, "iso_code"
        )


class GeoCommuneViewSet(BaseViewSetMixin[GeoCommune]):
    filterset_class = GeoCommuneFilter

    def get_serializer_class(self):
        if self.action == "retrieve":
            return GeoCommuneDetailSerializer

        return GeoCommuneSerializer

    def get_queryset(self):
        queryset = GeoCommune.objects.order_by("iso_code")
        return queryset

    @action(
        methods=["get"],
        detail=False,
        url_path="type-change-rates",
        permission_classes=[SuperAdminRolePermission],
    )
    def type_change_rates(self, request):
        """Per commune of the filtered list: detections of its latest year in zones à
        enjeux overlapping another type of that year, one of the two prescribable.
        `communes` is null above TYPE_CHANGE_RATES_MAX_COMMUNES."""
        queryset = self.filter_queryset(self.get_queryset())
        communes_count = queryset.count()
        if communes_count > TYPE_CHANGE_RATES_MAX_COMMUNES:
            return Response(
                {
                    "communes_count": communes_count,
                    "max_communes": TYPE_CHANGE_RATES_MAX_COMMUNES,
                    "communes": None,
                }
            )

        communes = list(queryset.order_by().values_list("id", "uuid"))
        counts = DetectionTypeOverlapService.compute_commune_type_changes(
            [commune_id for commune_id, _ in communes]
        )
        return Response(
            {
                "communes_count": communes_count,
                "max_communes": TYPE_CHANGE_RATES_MAX_COMMUNES,
                "communes": [
                    {
                        "uuid": commune_uuid,
                        "year": counts[commune_id].year,
                        "detections_count": counts[commune_id].detections_count,
                        "type_changing_count": counts[commune_id].type_changing_count,
                    }
                    for commune_id, commune_uuid in communes
                ],
            }
        )
