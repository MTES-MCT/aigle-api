from typing import List, Optional
from django.contrib.gis.geos import Polygon
from django.db.models import BooleanField, Case, Q, QuerySet, Value, When

from core.constants.geo import SRID
from core.models.geo_commune import GeoCommune
from core.models.tile_set import TileSetType, TileSetStatus
from core.permissions.user import UserPermission
from core.permissions.tile_set import TileSetPermission
from core.repository.detection import (
    DetectionRepository,
    RepoFilterCustomZone,
    RepoFilterInterfaceDrawn,
)
from core.services.detection_evolution import (
    DEFAULT_DETECTION_EVOLUTIONS,
    DetectionEvolution,
    MillesimeTimeline,
    communes_levels,
    disappeared_detections_q,
    new_detections_q,
    parse_evolutions,
)
from core.services.control_plan_filter import (
    CONTROL_PLAN_UUID_PARAM,
    control_plan_q,
    is_control_plan_filter_requested,
)
from core.utils.string import to_array


class DetectionGeoFilterService:
    def __init__(self, user, scoped_user_group=None):
        self.user = user
        self.scoped_user_group = scoped_user_group

    def apply_filters(self, queryset: QuerySet, filter_params: dict) -> QuerySet:
        queryset = self._filter_by_object_types(queryset, filter_params)
        queryset = self._apply_geographic_filtering(queryset, filter_params)
        queryset = self._apply_control_plan_filtering(queryset, filter_params)
        return self._apply_custom_zone_filtering(queryset, filter_params)

    def _apply_control_plan_filtering(
        self, queryset: QuerySet, filter_params: dict
    ) -> QuerySet:
        if not is_control_plan_filter_requested(filter_params):
            return queryset

        control_plan_filter = control_plan_q(
            user=self.user,
            scoped_user_group=self.scoped_user_group,
            detection_object_prefix="detection_object__",
            detection_prefix="",
            control_plan_uuid=filter_params.get(CONTROL_PLAN_UUID_PARAM),
        )
        if control_plan_filter is None:
            return queryset

        return queryset.filter(control_plan_filter)

    def _filter_by_object_types(
        self, queryset: QuerySet, filter_params: dict
    ) -> QuerySet:
        object_types_uuids = self._get_object_types_uuids(filter_params)
        return queryset.filter(
            detection_object__object_type__uuid__in=object_types_uuids
        )

    def _get_object_types_uuids(self, filter_params: dict) -> List[str]:
        return UserPermission(
            self.user, scoped_user_group=self.scoped_user_group
        ).resolve_object_type_uuids(
            requested_uuids=to_array(filter_params.get("objectTypesUuids"))
        )

    def _apply_geographic_filtering(
        self, queryset: QuerySet, filter_params: dict
    ) -> QuerySet:
        tile_sets_uuids = (
            filter_params.get("tileSetsUuids").split(",")
            if filter_params.get("tileSetsUuids")
            else []
        )

        polygon_requested = self._build_polygon_from_bbox(filter_params)

        geometry_accessible = UserPermission(
            user=self.user, scoped_user_group=self.scoped_user_group
        ).get_accessible_geometry(intersects_geometry=polygon_requested)

        if not geometry_accessible:
            return queryset.none()

        detection_tilesets_filter = TileSetPermission(
            user=self.user,
            scoped_user_group=self.scoped_user_group,
        ).get_last_detections_filters_detections(
            filter_tile_set_type_in=[TileSetType.PARTIAL, TileSetType.BACKGROUND],
            filter_tile_set_status_in=[TileSetStatus.VISIBLE, TileSetStatus.HIDDEN],
            filter_tile_set_intersects_geometry=geometry_accessible,
            filter_uuid_in=(tile_sets_uuids or None),
            filter_has_collectivities=True,
        )

        if not detection_tilesets_filter:
            return queryset.none()

        evolutions = parse_evolutions(filter_params.get("evolutions"))
        if evolutions == DEFAULT_DETECTION_EVOLUTIONS:
            return queryset.filter(detection_tilesets_filter)

        return self._filter_by_evolutions(
            queryset,
            evolutions=evolutions,
            last_detections_q=detection_tilesets_filter,
            geometry_accessible=geometry_accessible,
            tile_sets_uuids=tile_sets_uuids,
        )

    def _filter_by_evolutions(
        self,
        queryset: QuerySet,
        evolutions,
        last_detections_q,
        geometry_accessible,
        tile_sets_uuids: List[str],
    ) -> QuerySet:
        if not evolutions:
            return queryset.none()

        timeline = MillesimeTimeline(
            user=self.user,
            scoped_user_group=self.scoped_user_group,
            tile_sets_uuids=tile_sets_uuids,
        )
        communes = communes_levels(
            GeoCommune.objects.filter(geometry__intersects=geometry_accessible)
        )

        wheres = []
        if {DetectionEvolution.KNOWN, DetectionEvolution.NEW} <= evolutions:
            wheres.append(last_detections_q)
        elif DetectionEvolution.NEW in evolutions:
            wheres.append(last_detections_q & new_detections_q(timeline, communes))
        elif DetectionEvolution.KNOWN in evolutions:
            wheres.append(last_detections_q & ~new_detections_q(timeline, communes))

        disappeared_q = None
        if DetectionEvolution.DISAPPEARED in evolutions:
            disappeared_q = disappeared_detections_q(timeline, communes) & Q(
                geometry__intersects=geometry_accessible
            )
            wheres.append(disappeared_q)

        combined = wheres[0]
        for where in wheres[1:]:
            combined |= where
        queryset = queryset.filter(combined)

        if disappeared_q is not None:
            queryset = queryset.annotate(
                disappeared=Case(
                    When(disappeared_q, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )

        return queryset

    def _build_polygon_from_bbox(self, filter_params: dict) -> Optional[Polygon]:
        ne_lat = filter_params.get("neLat")
        ne_lng = filter_params.get("neLng")
        sw_lat = filter_params.get("swLat")
        sw_lng = filter_params.get("swLng")

        if not all([ne_lat, ne_lng, sw_lat, sw_lng]):
            return None

        polygon = Polygon.from_bbox((sw_lng, sw_lat, ne_lng, ne_lat))
        polygon.srid = SRID
        return polygon

    def _apply_custom_zone_filtering(
        self, queryset: QuerySet, filter_params: dict
    ) -> QuerySet:
        filter_custom_zone = RepoFilterCustomZone(
            custom_zone_uuids=(
                filter_params.get("customZonesUuids").split(",")
                if filter_params.get("customZonesUuids")
                else []
            ),
            interface_drawn=RepoFilterInterfaceDrawn[
                filter_params.get(
                    "interfaceDrawn",
                    RepoFilterInterfaceDrawn.INSIDE_SELECTED_ZONES.value,
                )
            ],
        )

        return DetectionRepository(initial_queryset=queryset).list_(
            filter_custom_zone=filter_custom_zone
        )
