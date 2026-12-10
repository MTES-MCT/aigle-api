from common.views.base import BaseViewSetMixin

from django_filters import FilterSet
from django_filters import NumberFilter, ChoiceFilter
from core.models.detection import Detection, DetectionSource

from core.models.detection_data import (
    DetectionControlStatus,
    DetectionPrescriptionStatus,
    DetectionValidationStatus,
)
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.status import HTTP_200_OK, HTTP_202_ACCEPTED
from core.constants.detection import DETECTION_EDIT_PERMISSION_DENIED_MESSAGE
from core.permissions.detection import DetectionPermission
from core.repository.detection import (
    RepoFilterInterfaceDrawn,
)
from core.services.detection_evolution import DetectionEvolution
from core.serializers.detection import (
    DetectionDetailSerializer,
    DetectionInputSerializer,
    DetectionMinimalSerializer,
    DetectionMultipleInputSerializer,
    DetectionSerializer,
    DetectionUpdateSerializer,
)
from core.utils.filters import ChoiceInFilter, UuidInFilter
from rest_framework.decorators import action

from core.views.detection.utils import (
    BOOLEAN_CHOICES,
    filter_prescripted,
    filter_score,
    require_custom_zones,
)


class DetectionGeoFilter(FilterSet):
    objectTypesUuids = UuidInFilter(method="pass_")
    customZonesUuids = UuidInFilter(method="pass_")
    tileSetsUuids = UuidInFilter(method="pass_")
    detectionValidationStatuses = ChoiceInFilter(
        field_name="detection_data__detection_validation_status",
        choices=DetectionValidationStatus.choices,
    )
    detectionControlStatuses = ChoiceInFilter(
        field_name="detection_data__detection_control_status",
        choices=DetectionControlStatus.choices,
    )
    detectionPrescriptionStatuses = ChoiceInFilter(
        field_name="detection_data__detection_prescription_status",
        choices=DetectionPrescriptionStatus.choices,
    )

    neLat = NumberFilter(method="pass_")
    neLng = NumberFilter(method="pass_")

    swLat = NumberFilter(method="pass_")
    swLng = NumberFilter(method="pass_")

    score = NumberFilter(method="filter_score")
    prescripted = ChoiceFilter(choices=BOOLEAN_CHOICES, method="filter_prescripted")
    interfaceDrawn = ChoiceFilter(
        choices=[(choice.value, choice.name) for choice in RepoFilterInterfaceDrawn],
        method="pass_",
    )
    controlPlan = ChoiceFilter(choices=BOOLEAN_CHOICES, method="pass_")
    # read by DetectionGeoFilterService: KNOWN,NEW when absent
    evolutions = ChoiceInFilter(
        choices=[
            (evolution.value, evolution.value) for evolution in DetectionEvolution
        ],
        method="pass_",
    )

    def pass_(self, queryset, name, value):  # noqa: ARG002
        return queryset

    class Meta:
        model = Detection
        fields = ["neLat", "neLng", "swLat", "swLng", "tileSetsUuids"]
        geo_field = "geometry"

    def filter_score(self, queryset, name, value):
        return filter_score(queryset, name, value)

    def filter_prescripted(self, queryset, name, value):
        return filter_prescripted(queryset, name, value)

    def filter_queryset(self, queryset):
        from core.services.detection_geo_filter import DetectionGeoFilterService
        from core.permissions.scope import resolve_scoped_user_group

        queryset = super().filter_queryset(queryset)

        filter_service = DetectionGeoFilterService(
            user=self.request.user,
            scoped_user_group=resolve_scoped_user_group(self.request),
        )
        return filter_service.apply_filters(queryset, self.data)


class DetectionGeoViewSet(BaseViewSetMixin[Detection]):
    filterset_class = DetectionGeoFilter

    def list(self, request, *args, **kwargs):
        require_custom_zones(request.query_params)
        return super().list(request, *args, **kwargs)

    @action(methods=["post"], detail=False, url_path="multiple")
    def edit_multiple(self, request):
        serializer = DetectionMultipleInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        uuids = set(serializer.validated_data["uuids"])
        detections = list(self.get_queryset().filter(uuid__in=uuids))

        # All or nothing: a uuid matching no row must deny the whole selection instead
        # of being silently dropped into a partial write.
        if len(detections) != len(uuids):
            raise PermissionDenied(DETECTION_EDIT_PERMISSION_DENIED_MESSAGE)

        from core.permissions.scope import resolve_scoped_user_group
        from core.services.detection_bulk_update import DetectionBulkUpdateService

        bulk_update_service = DetectionBulkUpdateService(
            user=request.user,
            scoped_user_group=resolve_scoped_user_group(request),
        )
        bulk_update_service.update_multiple_detections(
            detections=detections,
            update_data=serializer.validated_data,
        )

        return HttpResponse(status=HTTP_200_OK)

    def get_serializer_class(self):
        if self.action in ["create"]:
            return DetectionInputSerializer

        if self.action in ["partial_update", "update"]:
            return DetectionUpdateSerializer

        detail = bool(self.request.query_params.get("detail"))
        geo_feature = bool(self.request.query_params.get("geoFeature"))

        if self.action in ["list"] and geo_feature:
            return DetectionMinimalSerializer

        if detail:
            return DetectionDetailSerializer

        return DetectionSerializer

    def get_queryset(self):
        queryset = Detection.objects.order_by("tile_set__date", "id")
        queryset = queryset.prefetch_related(
            "detection_object", "detection_object__object_type", "tile", "tile_set"
        ).select_related("detection_data")
        return queryset

    @action(methods=["patch"], detail=True, url_path="force-visible")
    def force_visible(self, request, uuid):
        # get_queryset() is unscoped and filter_queryset is not applied to @action
        # routes, so this write has to be scoped explicitly.
        detection = get_object_or_404(self.get_queryset(), uuid=uuid)
        DetectionPermission.from_request(request).validate_detections_edit_permission(
            detections=[detection]
        )

        detection.detection_source = DetectionSource.INTERFACE_FORCED_VISIBLE
        detection.save()

        return HttpResponse(status=HTTP_202_ACCEPTED)
