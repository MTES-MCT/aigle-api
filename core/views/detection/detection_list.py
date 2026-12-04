from typing import Optional

from aigle.settings.base import DOMAIN
from common.views.base import BaseViewSetMixin

from django_filters import FilterSet, NumberFilter, ChoiceFilter, OrderingFilter
from django.db.models import QuerySet, OuterRef, Subquery, Q

from core.constants.labels import (
    DETECTION_CONTROL_STATUSES_NAMES_MAP,
    DETECTION_PRESCRIPTION_STATUSES_NAMES_MAP,
    DETECTION_SOURCE_NAMES_MAP,
    DETECTION_VALIDATION_STATUSES_NAMES_MAP,
)
from core.models.detection import Detection
from core.models.geo_custom_zone import GeoCustomZoneStatus
from django.http import JsonResponse
from django.db.models import Prefetch
from django.http import HttpResponse
import csv
from core.models.detection_object import DetectionObject
from django.contrib.gis.db.models.functions import Centroid

from django.db.models import F, Case, When, Value, Count
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionPrescriptionStatus,
    DetectionValidationStatus,
)
from core.models.tile_set import TileSet, TileSetStatus, TileSetType
from core.permissions.geo_custom_zone import GeoCustomZonePermission
from core.permissions.tile_set import TileSetPermission
from core.permissions.user import UserPermission
from core.repository.base import NumberRepoFilter, RepoFilterLookup
from core.repository.detection import (
    DetectionRepository,
    RepoFilterCustomZone,
    RepoFilterInterfaceDrawn,
)
from core.repository.tile_set import DEFAULT_VALUES
from core.services.control_plan_filter import (
    CONTROL_PLAN_UUID_PARAM,
    control_plan_q,
    is_control_plan_filter_requested,
)
from core.serializers.detection import (
    DetectionListItemSerializer,
)
from core.utils.filters import ChoiceInFilter, UuidInFilter

from core.utils.pagination import CachedCountLimitOffsetPagination
from core.utils.string import to_array, to_bool, to_enum_array
from core.views.detection.utils import (
    BOOLEAN_CHOICES,
    INTERFACE_DRAWN_CHOICES,
    require_custom_zones,
)
from rest_framework.decorators import action
from rest_framework import serializers
from rest_framework.response import Response
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models.functions import Coalesce
from openpyxl import Workbook
from io import BytesIO
from core.utils.orm import get_list_values_list


class DetectionListOverviewValidationStatusItemSerializer(serializers.Serializer):
    detectionValidationStatus = serializers.CharField(
        source="detection_validation_status"
    )
    count = serializers.IntegerField()


class DetectionListOverviewSerializer(serializers.Serializer):
    validationStatusesCount = DetectionListOverviewValidationStatusItemSerializer(
        many=True,
    )
    totalCount = serializers.IntegerField()


DOWNLOAD_FILE_HEADERS = [
    "Object n°",
    "URL",
    "Commune",
    "Type",
    "Parcelle (section)",
    "Parcelle (numéro)",
    "Score",
    "Source",
    "Statut de contrôle",
    "Prescription",
    "Statut de validation",
    "Millésimes",
    "Zones à enjeux",
    "x",
    "y",
]


class DownloadParamsSerializer(serializers.Serializer):
    FORMAT_CHOICES = ["csv", "xlsx"]

    outputFormat = serializers.ChoiceField(choices=FORMAT_CHOICES)


DEFAULT_ORDERING = "id"
DETECTION_CONTROL_STATUSES_ORDERED = [
    DetectionControlStatus.NOT_CONTROLLED,
    DetectionControlStatus.TO_CONTROL,
    DetectionControlStatus.CONTROLLED_FIELD,
    DetectionControlStatus.PRIOR_LETTER_SENT,
    DetectionControlStatus.ADMINISTRATIVE_CONSTRAINT,
    DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
    DetectionControlStatus.JUGEMENT,
    DetectionControlStatus.REHABILITATED,
    DetectionControlStatus.OBSERVARTION_REPORT_REDACTED,
]
DOWNLOAD_LIMIT_ROWS = 20000
# Read by the frontend (listed in CORS_EXPOSE_HEADERS) to warn about a truncated file.
EXPORT_ROW_COUNT_HEADER = "X-Export-Row-Count"
EXPORT_TRUNCATED_HEADER = "X-Export-Truncated"


def order_queryset(queryset: QuerySet[Detection], ordering: str) -> QuerySet[Detection]:
    if "parcel" in ordering:
        distincts = [
            "detection_object__parcel__section",
            "detection_object__parcel__num_parcel",
        ]

        if ordering.startswith("-"):
            order_bys = [f"-{field}" for field in distincts]
        else:
            order_bys = distincts

    elif "detectionControlStatus" in ordering:
        if ordering.startswith("-"):
            detection_control_statuses_ordered = list(
                reversed(DETECTION_CONTROL_STATUSES_ORDERED)
            )
        else:
            detection_control_statuses_ordered = DETECTION_CONTROL_STATUSES_ORDERED

        whens = [
            When(
                detection_data__detection_control_status=detection_control_status,
                then=Value(i),
            )
            for i, detection_control_status in enumerate(
                detection_control_statuses_ordered
            )
        ]

        case_expression = Case(*whens)

        queryset = (
            queryset.annotate(status_order=case_expression)
            .distinct("status_order", DEFAULT_ORDERING)
            .order_by("status_order", DEFAULT_ORDERING)
        )

        return queryset

    else:
        order_bys = [ordering]
        distincts = [ordering.lstrip("-")]

    if DEFAULT_ORDERING not in ordering:
        order_bys = [*order_bys, DEFAULT_ORDERING]
        distincts = [*distincts, DEFAULT_ORDERING]

    queryset = queryset.order_by(*order_bys)
    queryset = queryset.distinct(*distincts)

    return queryset


class DetectionListFilter(FilterSet):
    class Meta:
        model = Detection
        fields = [
            "objectTypesUuids",
            "detectionValidationStatuses",
            "detectionControlStatuses",
            "score",
            "prescripted",
            "interfaceDrawn",
            "customZonesUuids",
            "communesUuids",
            "epcisUuids",
            "departmentsUuids",
            "regionsUuids",
            "parcelsUuids",
            "controlPlan",
        ]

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

    communesUuids = UuidInFilter(method="pass_")
    epcisUuids = UuidInFilter(method="pass_")
    departmentsUuids = UuidInFilter(method="pass_")
    regionsUuids = UuidInFilter(method="pass_")

    parcelsUuids = UuidInFilter(method="pass_")
    controlPlan = ChoiceFilter(choices=BOOLEAN_CHOICES, method="pass_")

    ordering = OrderingFilter(
        fields=["score", "id", "parcel", "detectionControlStatus"],
        method="pass_",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        view = (
            kwargs.get("request", None).parser_context.get("view")
            if "request" in kwargs
            else None
        )

        # Not the overview: order_queryset's distinct(fields) cannot go with its annotate().
        self.ordered = bool(view and view.action in ["list", "download"])

    def pass_(self, queryset, name, value):
        return queryset

    def get_ordering(self) -> Optional[str]:
        # The form splits the param on commas, order_queryset sorts on one key.
        orderings = [
            ordering
            for ordering in self.form.cleaned_data.get("ordering") or []
            if ordering
        ]
        if len(orderings) > 1:
            raise serializers.ValidationError(
                {"ordering": ["Un seul critère de tri est accepté."]}
            )
        return orderings[0] if orderings else None

    def filter_queryset(self, queryset):
        require_custom_zones(self.data)
        ordering = self.get_ordering()

        user_permission = UserPermission.from_request(self.request)

        collectivity_filter = user_permission.get_collectivity_filter(
            communes_uuids=to_array(self.data.get("communesUuids")),
            epcis_uuids=to_array(self.data.get("epcisUuids")),
            departments_uuids=to_array(self.data.get("departmentsUuids")),
            regions_uuids=to_array(self.data.get("regionsUuids")),
        )

        detection_tilesets_filter = TileSetPermission.from_request(
            self.request
        ).get_last_detections_filters_detections(
            filter_tile_set_type_in=[TileSetType.PARTIAL, TileSetType.BACKGROUND],
            filter_tile_set_status_in=[TileSetStatus.VISIBLE, TileSetStatus.HIDDEN],
            filter_collectivities=collectivity_filter,
            filter_has_collectivities=True,
        )

        if not detection_tilesets_filter:
            return queryset.none()

        repo = DetectionRepository()

        queryset = repo.filter_(
            queryset=queryset,
            filter_score=NumberRepoFilter(
                lookup=RepoFilterLookup.GTE, number=float(self.data.get("score", "0"))
            ),
            filter_parcel_uuid_in=to_array(self.data.get("parcelsUuids")),
            filter_object_type_uuid_in=user_permission.resolve_object_type_uuids(
                requested_uuids=to_array(self.data.get("objectTypesUuids"))
            ),
            filter_custom_zone=RepoFilterCustomZone(
                interface_drawn=RepoFilterInterfaceDrawn[
                    self.data.get(
                        "interfaceDrawn",
                        RepoFilterInterfaceDrawn.INSIDE_SELECTED_ZONES.value,
                    )
                ],
                custom_zone_uuids=to_array(
                    self.data.get("customZonesUuids"), default_value=[]
                ),
            ),
            filter_detection_validation_status_in=to_enum_array(
                DetectionValidationStatus,
                self.data.get("detectionValidationStatuses"),
            ),
            filter_detection_control_status_in=to_enum_array(
                DetectionControlStatus,
                self.data.get("detectionControlStatuses"),
            ),
            filter_prescribed=to_bool(self.data.get("prescripted")),
            filter_collectivities=collectivity_filter,
        )
        queryset = queryset.filter(detection_tilesets_filter)

        if is_control_plan_filter_requested(self.data):
            control_plan_filter = control_plan_q(
                user=self.request.user,
                scoped_user_group=user_permission.scoped_user_group,
                detection_object_prefix="detection_object__",
                detection_prefix="",
                control_plan_uuid=self.data.get(CONTROL_PLAN_UUID_PARAM),
            )
            if control_plan_filter is not None:
                queryset = queryset.filter(control_plan_filter)

        queryset = queryset.defer(
            "geometry",
            "tile__geometry",
            "detection_object__parcel__geometry",
            "detection_object__commune__geometry",
        )

        geo_custom_zones_prefetch, geo_custom_zones_category_prefetch = (
            GeoCustomZonePermission.from_request(self.request).get_detection_prefetch()
        )

        queryset = queryset.prefetch_related(
            "detection_object",
            "detection_object__object_type",
            "detection_object__parcel",
            "detection_object__commune",
            "detection_object__detections",
            Prefetch(
                "detection_object__tile_sets",
                queryset=TileSet.objects.filter(
                    tile_set_status__in=DEFAULT_VALUES["filter_tile_set_status_in"],
                    tile_set_type__in=[
                        TileSetType.BACKGROUND,
                        TileSetType.PARTIAL,
                    ],
                )
                .order_by(*DEFAULT_VALUES["order_bys"])
                .distinct(),
            ),
            geo_custom_zones_prefetch,
            geo_custom_zones_category_prefetch,
            "detection_data",
            "tile_set",
        ).select_related("detection_data")

        if self.ordered:
            queryset = order_queryset(
                queryset=queryset, ordering=ordering or DEFAULT_ORDERING
            )

        return queryset


class DetectionListViewSet(BaseViewSetMixin[Detection]):
    filterset_class = DetectionListFilter
    serializer_class = DetectionListItemSerializer
    queryset = Detection.objects
    pagination_class = CachedCountLimitOffsetPagination

    def get_filtered_queryset(self):
        queryset = self.filter_queryset(self.get_queryset())

        tile_sets_subquery = (
            DetectionObject.objects.filter(id=OuterRef("detection_object__id"))
            .annotate(
                tile_set_names=ArrayAgg(
                    "tile_sets__name", distinct=True, default=Value([])
                )
            )
            .values("tile_set_names")[:1]
        )

        # Deactivated zones must not surface in the export. `default=[]` keeps the value
        # a list (never NULL) for objects whose zones are all inactive, so process_rows'
        # set(...) stays safe.
        custom_zones_subquery = (
            DetectionObject.objects.filter(id=OuterRef("detection_object__id"))
            .annotate(
                zone_names=ArrayAgg(
                    Coalesce(
                        "geo_custom_zones__geo_custom_zone_category__name",
                        "geo_custom_zones__name",
                    ),
                    distinct=True,
                    filter=Q(
                        geo_custom_zones__geo_custom_zone_status=GeoCustomZoneStatus.ACTIVE
                    ),
                    default=Value([]),
                ),
            )
            .values("zone_names")[:1]
        )

        queryset = queryset.annotate(
            tile_sets=Subquery(tile_sets_subquery),
            geo_custom_zones=Subquery(custom_zones_subquery),
            geometry_center=Centroid("geometry"),
        )

        if self.action == "download":
            queryset = get_list_values_list(
                queryset,
                "detection_object__id",
                "detection_object__uuid",
                "detection_object__commune__name",
                "detection_object__object_type__name",
                "detection_object__parcel__section",
                "detection_object__parcel__num_parcel",
                "score",
                "detection_source",
                "detection_data__detection_control_status",
                "detection_data__detection_prescription_status",
                "detection_data__detection_validation_status",
                "tile_sets",
                "geo_custom_zones",
                "geometry_center",
                # DISTINCT ON can only name a selected annotation (the control status
                # sort): kept as a trailing column that process_rows does not read.
                *[
                    name
                    for name in queryset.query.distinct_fields
                    if name in queryset.query.annotations
                ],
            )

        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.get_filtered_queryset()

        page = self.paginate_queryset(queryset)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)

        return Response(serializer.data)

    @action(methods=["get"], detail=False, url_path="download")
    def download(self, request):
        params_serializer = DownloadParamsSerializer(data=request.GET)
        params_serializer.is_valid(raise_exception=True)

        queryset = self.get_filtered_queryset()

        # safety to not consume too much memory and kill the api
        # (the extra row flags a truncated export without a COUNT query)
        rows = list(queryset[: DOWNLOAD_LIMIT_ROWS + 1])
        truncated = len(rows) > DOWNLOAD_LIMIT_ROWS

        results = process_rows(rows[:DOWNLOAD_LIMIT_ROWS])

        response = HttpResponse()
        response[EXPORT_ROW_COUNT_HEADER] = str(len(results))
        response[EXPORT_TRUNCATED_HEADER] = "true" if truncated else "false"
        if params_serializer.validated_data["outputFormat"] == "xlsx":
            response["Content-Disposition"] = (
                'attachment; filename="detection_list.xlsx"'
            )
            response.headers["Content-Type"] = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )

        if params_serializer.validated_data["outputFormat"] == "csv":
            response["Content-Disposition"] = (
                'attachment; filename="detection_list.csv"'
            )
            response.headers["Content-Type"] = "text/csv"

        if params_serializer.validated_data["outputFormat"] == "xlsx":
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(DOWNLOAD_FILE_HEADERS)
            for row in results:
                worksheet.append(row)
            buffer = BytesIO()
            workbook.save(buffer)
            buffer.seek(0)
            response.write(buffer.getvalue())

        if params_serializer.validated_data["outputFormat"] == "csv":
            writer = csv.writer(response)
            writer.writerow(DOWNLOAD_FILE_HEADERS)
            writer.writerows(results)

        return response

    @action(methods=["get"], detail=False, url_path="overview")
    def get_overview(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        queryset = (
            queryset.values(
                detection_validation_status=F(
                    "detection_data__detection_validation_status"
                ),
            )
            .annotate(
                count=Count("id", distinct=True),
            )
            .order_by("detection_validation_status")
        )

        statuses_count_raw = queryset.all()
        overview = DetectionListOverviewSerializer(
            data={
                "validationStatusesCount": [
                    DetectionListOverviewValidationStatusItemSerializer(
                        statuses_count
                    ).data
                    for statuses_count in statuses_count_raw
                ],
                "totalCount": sum(
                    [status_count["count"] for status_count in statuses_count_raw]
                ),
            }
        )

        return JsonResponse(overview.initial_data)


def process_rows(results):
    combined_data = {}

    ID_INDEX = 0
    UUID_INDEX = 1
    SCORE_INDEX = 6
    SOURCE_INDEX = 7
    DETECTION_CONTROL_STATUS_INDEX = 8
    DETECTION_PRESCRIPTION_STATUS_INDEX = 9
    DETECTION_VALIDATION_STATUS_INDEX = 10
    TILE_SETS_INDEX = 11
    CUSTOM_ZONES_INDEX = 12
    GEOMETRY_CENTER_INDEX = 13

    for row in results:
        obj_id = row[ID_INDEX]

        row[SOURCE_INDEX] = DETECTION_SOURCE_NAMES_MAP.get(
            row[SOURCE_INDEX], row[SOURCE_INDEX]
        )
        row[DETECTION_CONTROL_STATUS_INDEX] = DETECTION_CONTROL_STATUSES_NAMES_MAP.get(
            row[DETECTION_CONTROL_STATUS_INDEX], row[DETECTION_CONTROL_STATUS_INDEX]
        )
        row[DETECTION_PRESCRIPTION_STATUS_INDEX] = (
            DETECTION_PRESCRIPTION_STATUSES_NAMES_MAP.get(
                row[DETECTION_PRESCRIPTION_STATUS_INDEX]
                or DetectionPrescriptionStatus.NOT_PRESCRIBED
            )
        )
        row[DETECTION_VALIDATION_STATUS_INDEX] = (
            DETECTION_VALIDATION_STATUSES_NAMES_MAP.get(
                row[DETECTION_VALIDATION_STATUS_INDEX],
                row[DETECTION_VALIDATION_STATUS_INDEX],
            )
        )

        row[UUID_INDEX] = f"https://{DOMAIN}/map?detectionObjectUuid={row[UUID_INDEX]}"

        row[SCORE_INDEX] = "{:.2f}".format(row[SCORE_INDEX] * 100)

        if obj_id not in combined_data:
            combined_data[obj_id] = [
                row,
                set(row[TILE_SETS_INDEX]),
                set(row[CUSTOM_ZONES_INDEX]),
            ]
        else:
            combined_data[obj_id][1].update(row[TILE_SETS_INDEX])
            combined_data[obj_id][2].update(row[CUSTOM_ZONES_INDEX])

    final_results = []
    for base_data, tile_sets, custom_zones in combined_data.values():
        result = [
            *base_data[:TILE_SETS_INDEX],
            # sorted: a set's order changes from one process to another
            ", ".join(sorted(tile_sets)),
            ", ".join(
                sorted(custom_zone for custom_zone in custom_zones if custom_zone)
            ),
            base_data[GEOMETRY_CENTER_INDEX].x,
            base_data[GEOMETRY_CENTER_INDEX].y,
        ]
        final_results.append(result)

    return final_results
