from common.views.base import BaseViewSetMixin

from django_filters import (
    FilterSet,
    CharFilter,
    NumberFilter,
    ChoiceFilter,
    OrderingFilter,
)

from core.models.detection_data import (
    DetectionControlStatus,
    DetectionValidationStatus,
)
from core.models.parcel import Parcel
from core.serializers.parcel import (
    ParcelDetailSerializer,
    ParcelListItemSerializer,
    ParcelSerializer,
    ParcelOverviewSerializer,
)
from core.permissions.geo_custom_zone import GeoCustomZonePermission
from core.services.parcel_filter import ParcelFilterService
from core.utils.filters import ChoiceInFilter, UuidInFilter
from rest_framework.response import Response
from rest_framework.decorators import action

from core.services.parcel import ParcelService

from core.utils.pagination import CachedCountLimitOffsetPagination
from core.views.detection.utils import BOOLEAN_CHOICES, INTERFACE_DRAWN_CHOICES


class ParcelFilter(FilterSet):
    sectionQ = CharFilter(method="pass_")
    numParcelQ = CharFilter(method="pass_")

    section = CharFilter(method="pass_")
    numParcel = CharFilter(method="pass_")

    objectTypesUuids = UuidInFilter(method="pass_")
    detectionValidationStatuses = ChoiceInFilter(
        method="pass_",
        choices=DetectionValidationStatus.choices,
    )
    detectionControlStatuses = ChoiceInFilter(
        method="pass_",
        choices=DetectionControlStatus.choices,
    )

    score = NumberFilter(method="pass_")
    prescripted = ChoiceFilter(choices=BOOLEAN_CHOICES, method="pass_")
    interfaceDrawn = ChoiceFilter(choices=INTERFACE_DRAWN_CHOICES, method="pass_")
    customZonesUuids = UuidInFilter(method="pass_")
    controlPlan = ChoiceFilter(choices=BOOLEAN_CHOICES, method="pass_")

    communesUuids = UuidInFilter(method="pass_")
    epcisUuids = UuidInFilter(method="pass_")
    departmentsUuids = UuidInFilter(method="pass_")
    regionsUuids = UuidInFilter(method="pass_")

    ordering = OrderingFilter(fields=["parcel", "detectionsCount"], method="pass_")

    class Meta:
        model = Parcel
        fields = ["communesUuids", "sectionQ", "numParcelQ"]

    def pass_(self, queryset, name, value):  # noqa: ARG002
        return queryset

    def filter_queryset(self, queryset):
        from core.permissions.scope import resolve_scoped_user_group

        filter_service = ParcelFilterService(
            user=self.request.user,
            scoped_user_group=resolve_scoped_user_group(self.request),
        )
        return filter_service.apply_filters(queryset, self.data)


class ParcelViewSet(BaseViewSetMixin[Parcel]):
    filterset_class = ParcelFilter
    queryset = Parcel.objects
    pagination_class = CachedCountLimitOffsetPagination

    def get_serializer_class(self):
        if self.action in ["retrieve", "get_download_infos"]:
            return ParcelDetailSerializer

        if self.action == "list_items":
            return ParcelListItemSerializer

        return ParcelSerializer

    def retrieve(self, request, uuid):
        from core.permissions.scope import resolve_scoped_user_group

        instance = ParcelService.get_parcel_detail(
            uuid=uuid,
            user=request.user,
            scoped_user_group=resolve_scoped_user_group(request),
        )
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(methods=["get"], detail=True)
    def get_download_infos(self, request, uuid):
        ParcelService.log_parcel_download(
            user=request.user,
            parcel_uuid=uuid,
            detection_object_uuid=request.GET.get("detectionObjectUuid"),
        )
        return self.retrieve(request, uuid)

    @action(methods=["get"], detail=False)
    def suggest_section(self, request):
        section_query = request.GET.get("sectionQ")
        if not section_query:
            return Response([])

        queryset = self.filter_queryset(self.get_queryset())
        suggestions = ParcelService.get_section_suggestions(
            queryset=queryset, section_query=section_query
        )
        return Response(suggestions)

    @action(methods=["get"], detail=False)
    def suggest_num_parcel(self, request):
        num_parcel_query = request.GET.get("numParcelQ")
        if not num_parcel_query:
            return Response([])

        queryset = self.filter_queryset(self.get_queryset())
        suggestions = ParcelService.get_num_parcel_suggestions(
            queryset=queryset, num_parcel_query=num_parcel_query
        )
        return Response(suggestions)

    @action(methods=["get"], detail=False)
    def list_items(self, request):
        from core.permissions.scope import resolve_scoped_user_group

        filter_service = ParcelFilterService(
            user=self.request.user,
            scoped_user_group=resolve_scoped_user_group(self.request),
        )

        filter_instance = self.filterset_class(
            request.GET, queryset=self.get_queryset(), request=request
        )
        filter_params = filter_instance.data

        queryset = filter_service.apply_filters(
            queryset=self.get_queryset(),
            filter_params=filter_params,
            filter_has_detections=True,
            with_details=True,
        )

        geo_custom_zones_prefetch, geo_custom_zones_category_prefetch = (
            GeoCustomZonePermission.from_request(self.request).get_parcel_prefetch()
        )

        queryset = queryset.prefetch_related(
            geo_custom_zones_prefetch,
            geo_custom_zones_category_prefetch,
        )

        queryset = queryset.distinct()
        page = self.paginate_queryset(queryset)

        parcels = list(queryset) if page is None else page
        serializer = self.get_serializer(
            parcels,
            many=True,
            context={
                **self.get_serializer_context(),
                "control_statuses": ParcelService.get_control_statuses(parcels),
            },
        )

        if page is not None:
            return self.get_paginated_response(serializer.data)

        return Response(serializer.data)

    @action(methods=["get"], detail=False, url_path="overview")
    def get_overview(self, request):
        from core.permissions.scope import resolve_scoped_user_group

        filter_service = ParcelFilterService(
            user=self.request.user,
            scoped_user_group=resolve_scoped_user_group(self.request),
        )

        filter_instance = self.filterset_class(
            request.GET, queryset=self.get_queryset(), request=request
        )
        filter_params = filter_instance.data
        queryset = filter_service.apply_filters(
            queryset=self.get_queryset(),
            filter_params=filter_params,
            filter_has_detections=True,
            with_details=True,
        )

        data = ParcelService.get_parcel_overview_statistics(queryset=queryset)
        serializer = ParcelOverviewSerializer(data)
        return Response(serializer.data)
