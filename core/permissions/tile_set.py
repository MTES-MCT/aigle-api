import hashlib
import logging
from collections import defaultdict
from datetime import date as date_type
from dateutil.relativedelta import relativedelta
from typing import List, Optional, TypedDict, Tuple
from core.constants.collectivity import (
    COLLECTIVITY_LEVELS,
    COMMUNE_LOOKUP_BY_LEVEL,
)
from core.constants.order_by import TILE_SETS_ORDER_BYS
from core.models.geo_zone import GeoZone
from core.models.tile_set import TileSet, TileSetType, TileSetStatus
from core.models.user import User, UserRole
from core.permissions.base import BasePermission
from core.utils.cache import (
    get_or_compute,
    get_tileset_filter_cache_key,
    TILESET_FILTER_CACHE_TTL,
)
from core.utils.postgis import GeometryType, GetGeometryType
from django.db.models import QuerySet, Count, Case, When, F, FloatField
from functools import reduce
from operator import or_
from django.db.models import Q
from django.db.models.expressions import Window
from django.db.models.functions import RowNumber, Cast
from django.contrib.gis.geos import Point
from django.contrib.gis.geos.collections import MultiPolygon
from django.contrib.gis.db.models.functions import Area, Intersection, Union
from django.contrib.gis.db.models.fields import GeometryField

from core.repository.base import CollectivityRepoFilter
from core.repository.tile_set import TileSetRepository

logger = logging.getLogger(__name__)


class TileSetPreview(TypedDict):
    tile_set: TileSet
    preview: bool


class TileSetPermission(
    BasePermission[TileSet],
):
    def __init__(
        self,
        user: User,
        initial_queryset: Optional[QuerySet[TileSet]] = None,
        scoped_user_group=None,
    ):
        self.repository = TileSetRepository(initial_queryset=initial_queryset)
        self.user = user
        self.scoped_user_group = scoped_user_group

    @classmethod
    def from_request(
        cls,
        request,
        initial_queryset: Optional[QuerySet[TileSet]] = None,
    ) -> "TileSetPermission":
        from core.permissions.scope import resolve_scoped_user_group

        return cls(
            user=request.user,
            initial_queryset=initial_queryset,
            scoped_user_group=resolve_scoped_user_group(request),
        )

    def _is_unrestricted(self) -> bool:
        return (
            self.user.user_role == UserRole.SUPER_ADMIN
            and self.scoped_user_group is None
        )

    def list_(self, *args, **kwargs):
        self.filter_(*args, **kwargs)
        return self.repository.list_(
            *args,
            **kwargs,
        )

    def get_previews(
        self,
        filter_tile_set_intersects_geometry: Optional[MultiPolygon] = None,
        include_tile_set_id: Optional[int] = None,
        *args,
        **kwargs,
    ) -> List[TileSetPreview]:
        queryset = self.filter_(
            filter_tile_set_type_in=[TileSetType.PARTIAL, TileSetType.BACKGROUND],
            filter_tile_set_intersects_geometry=filter_tile_set_intersects_geometry,
            order_bys=["-date"],
            *args,
            **kwargs,
        )
        tile_sets = list(queryset.all())

        if not tile_sets:
            return []

        tile_sets_most_recent_map = {}
        tile_set_six_years = (
            get_tile_set_years_ago(tile_sets=tile_sets, relative_years=6)
            or tile_sets[len(tile_sets) - 1]
        )
        tile_sets_most_recent_map[tile_set_six_years.id] = tile_set_six_years

        tile_sets_most_recent_map[tile_sets[0].id] = tile_sets[0]

        for tile_set in tile_sets:
            if not tile_sets_most_recent_map.get(tile_set.id):
                tile_sets_most_recent_map[tile_set.id] = tile_set
                break

        for tile_set in tile_sets:
            if tile_set.id == include_tile_set_id:
                tile_sets_most_recent_map[tile_set.id] = tile_set

        tile_set_previews = []

        for tile_set in sorted(
            tile_sets_most_recent_map.values(), key=lambda t: t.date
        ):
            tile_set_previews.append(
                {
                    "tile_set": tile_set,
                    "preview": True
                    if tile_sets_most_recent_map.get(tile_set.id)
                    else False,
                }
            )

        return sorted(tile_set_previews, key=lambda tpreview: tpreview["tile_set"].date)

    def filter_(self, *args, **kwargs):
        if self.scoped_user_group:
            geo_zones_accessibles = GeoZone.objects.filter(
                user_groups=self.scoped_user_group
            ).values("id", "geo_zone_type")
        else:
            geo_zones_accessibles = GeoZone.objects.filter(
                user_groups__user_user_groups__user=self.user
            ).values("id", "geo_zone_type")

        geo_zones_accessibles_map = defaultdict(list)

        for geo_zone in geo_zones_accessibles:
            geo_zones_accessibles_map[geo_zone["geo_zone_type"]].append(geo_zone["id"])

        collectivity_filter = CollectivityRepoFilter(
            **{
                f"{level.lower()}_ids": geo_zones_accessibles_map.get(level)
                for level in COLLECTIVITY_LEVELS
            }
        )

        # An empty collectivity filter makes the repository skip filtering entirely,
        # which would hand a zone-less group EVERY tile set (i.e. every year). A user
        # or an impersonated group with no accessible zone must see none.
        if collectivity_filter.is_empty() and not self._is_unrestricted():
            self.repository.initial_queryset = self.repository.initial_queryset.none()
            return self.repository.initial_queryset

        self.repository.initial_queryset = self.repository.filter_(
            queryset=self.repository.initial_queryset,
            filter_collectivities=collectivity_filter,
        )

        self.repository.initial_queryset = self.repository.filter_(
            queryset=self.repository.initial_queryset, *args, **kwargs
        )

        return self.repository.initial_queryset

    def get_last_detections_filters_parcels(self, *args, **kwargs):
        return self._get_last_detections_filters(
            detection_object_prefix="detection_objects__",
            detection_prefix="detection_objects__detections__",
            *args,
            **kwargs,
        )

    def get_last_detections_filters_detections(self, *args, **kwargs):
        return self._get_last_detections_filters(
            detection_object_prefix="detection_object__",
            detection_prefix="",
            *args,
            **kwargs,
        )

    def _get_last_detections_filters(
        self, detection_object_prefix: str, detection_prefix: str, *args, **kwargs
    ) -> Optional[Q]:
        intersects_geometry = kwargs.pop("filter_tile_set_intersects_geometry", None)

        cached_tilesets = self._get_cached_tilesets(*args, **kwargs)

        return self._build_q_from_tilesets(
            cached_tilesets,
            detection_object_prefix,
            detection_prefix,
            intersects_geometry,
        )

    def _get_tileset_cache_hash(self, **kwargs) -> str:
        parts = sorted(f"{k}={v}" for k, v in kwargs.items())
        return hashlib.md5(":".join(parts).encode()).hexdigest()[:12]

    def _get_cached_tilesets(self, *args, **kwargs) -> List[dict]:
        scoped_group_id = self.scoped_user_group.id if self.scoped_user_group else None
        cache_key = get_tileset_filter_cache_key(
            self.user.id, scoped_group_id, self._get_tileset_cache_hash(**kwargs)
        )
        return get_or_compute(
            cache_key,
            lambda: self._compute_tilesets(*args, **kwargs),
            TILESET_FILTER_CACHE_TTL,
        )

    def _compute_tilesets(self, *args, **kwargs) -> List[dict]:
        """Most-recent tile set per accessible geo zone, as plain dicts (the cached
        value). The per-request bbox is intentionally NOT an input here — it is
        applied later in _build_q_from_tilesets — so the cache is reused across pans."""
        queryset = self.filter_(*args, **kwargs, order_bys=["-date"])
        queryset = queryset.prefetch_related("geo_zones")
        queryset = queryset.annotate(
            row_number=Window(
                expression=RowNumber(),
                partition_by=[F("geo_zones__id")],
                order_by=[F("date").desc(), F("id").desc()],
            )
        )
        queryset = queryset.only(
            "id", "tile_set_type", "geo_zones__id", "geo_zones__geo_zone_type"
        )

        result = []
        for tile_set in queryset.filter(row_number=1):
            geo_zones_map = {}
            for gz in tile_set.geo_zones.all():
                geo_zones_map.setdefault(gz.geo_zone_type, []).append(gz.id)
            result.append(
                {
                    "id": tile_set.id,
                    "tile_set_type": tile_set.tile_set_type,
                    "geo_zones": geo_zones_map,
                }
            )

        return result

    @staticmethod
    def _build_q_from_tilesets(
        cached_tilesets: List[dict],
        detection_object_prefix: str,
        detection_prefix: str,
        intersects_geometry,
    ) -> Optional[Q]:
        wheres_zones: List[Q] = []
        wheres: List[Q] = []

        for i, ts_info in enumerate(cached_tilesets):
            where = Q(**{f"{detection_prefix}tile_set__id": ts_info["id"]})

            where_zones = Q()
            gz = ts_info["geo_zones"]
            # AND across levels, as before: a tile set carrying zones at two levels
            # only covers detections satisfying both.
            for level, lookup in COMMUNE_LOOKUP_BY_LEVEL.items():
                if gz.get(level):
                    where_zones &= Q(
                        **{
                            f"{detection_object_prefix}commune__{lookup}__in": gz[
                                level
                            ],
                        }
                    )

            # A tile set carrying zones we cannot express against a commune (only
            # custom zones, say) would otherwise leave where_zones empty, which reads
            # as "no geographic restriction" — every detection nationwide would match
            # it, and `~Q()` below would then subtract everything from every later
            # tile set. Match nothing instead.
            if gz and not where_zones:
                where_zones = Q(pk__in=[])

            wheres_zones.append(where_zones)
            where &= where_zones

            subtracted: set = set()

            for i_previous in range(i):
                prev = cached_tilesets[i_previous]

                if (
                    ts_info["tile_set_type"] == TileSetType.BACKGROUND
                    and prev["tile_set_type"] == TileSetType.PARTIAL
                ):
                    continue

                previous_zones = wheres_zones[i_previous]

                if previous_zones in subtracted:
                    continue

                subtracted.add(previous_zones)
                where &= ~previous_zones

            wheres.append(where)

        if not wheres:
            return None

        combined = wheres[0] if len(wheres) == 1 else reduce(or_, wheres)

        if intersects_geometry:
            combined &= Q(
                **{f"{detection_prefix}geometry__intersects": intersects_geometry}
            )

        return combined

    def get_user_tile_sets(
        self,
        filter_tile_set_status__in: Optional[List[TileSetStatus]] = None,
        filter_tile_set_type__in: Optional[List[TileSetType]] = None,
        filter_tile_set_contains_point: Optional[Point] = None,
        filter_tile_set_intersects_geometry: Optional[MultiPolygon] = None,
        filter_tile_set_uuid__in: Optional[List[str]] = None,
        order_bys: Optional[List[str]] = None,
    ) -> Tuple[QuerySet[TileSet], Optional[MultiPolygon]]:
        if filter_tile_set_status__in is None:
            filter_tile_set_status__in = [TileSetStatus.VISIBLE, TileSetStatus.HIDDEN]

        if filter_tile_set_type__in is None:
            filter_tile_set_type__in = [
                TileSetType.INDICATIVE,
                TileSetType.PARTIAL,
                TileSetType.BACKGROUND,
            ]

        if order_bys is None:
            order_bys = TILE_SETS_ORDER_BYS

        if not self._is_unrestricted():
            final_union = self._get_user_geo_union(filter_tile_set_intersects_geometry)
            intersection = Intersection("union_geometry", final_union)
        else:
            final_union = None
            intersection = None

        tile_sets = TileSet.objects.filter(
            tile_set_status__in=filter_tile_set_status__in,
            tile_set_type__in=filter_tile_set_type__in,
        ).order_by(*order_bys)

        if intersection is not None:
            tile_sets = tile_sets.annotate(
                geo_zone_count=Count("geo_zones"),
                union_geometry=Case(
                    When(geo_zone_count=1, then=F("geo_zones__geometry")),
                    default=Union("geo_zones__geometry"),
                    output_field=GeometryField(),
                ),
                intersection=intersection,
                intersection_type=GetGeometryType("intersection"),
                intersection_area=Cast(Area("intersection"), FloatField()),
            )
        else:
            if filter_tile_set_intersects_geometry:
                tile_sets = tile_sets.annotate(
                    geo_zone_count=Count("geo_zones"),
                    union_geometry=Case(
                        When(geo_zone_count=1, then=F("geo_zones__geometry")),
                        default=Union("geo_zones__geometry"),
                        output_field=GeometryField(),
                    ),
                    intersection=Case(
                        When(
                            geo_zone_count=1,
                            then=Intersection(
                                F("geo_zones__geometry"),
                                filter_tile_set_intersects_geometry,
                            ),
                        ),
                        default=Intersection(
                            Union("geo_zones__geometry"),
                            filter_tile_set_intersects_geometry,
                        ),
                        output_field=GeometryField(),
                    ),
                    intersection_type=GetGeometryType("intersection"),
                    intersection_area=Cast(Area("intersection"), FloatField()),
                )
            else:
                tile_sets = tile_sets.annotate(
                    geo_zone_count=Count("geo_zones"),
                    union_geometry=Case(
                        When(geo_zone_count=1, then=F("geo_zones__geometry")),
                        default=Union("geo_zones__geometry"),
                        output_field=GeometryField(),
                    ),
                    intersection=Case(
                        When(geo_zone_count=1, then=F("geo_zones__geometry")),
                        default=Union("geo_zones__geometry"),
                        output_field=GeometryField(),
                    ),
                    intersection_type=GetGeometryType("intersection"),
                    intersection_area=Cast(Area("intersection"), FloatField()),
                )

        tile_sets = tile_sets.filter(
            (
                Q(geo_zone_count=0)
                | (
                    Q(intersection__isnull=False)
                    & Q(
                        intersection_type__in=[
                            GeometryType.POLYGON,
                            GeometryType.MULTIPOLYGON,
                        ]
                    )
                    & Q(intersection_area__gt=0)
                )
            )
        )

        if filter_tile_set_contains_point:
            tile_sets = tile_sets.filter(
                Q(intersection__contains=filter_tile_set_contains_point)
            )

        if filter_tile_set_intersects_geometry:
            tile_sets = tile_sets.filter(
                Q(intersection__intersects=filter_tile_set_intersects_geometry)
            )

        if filter_tile_set_uuid__in:
            tile_sets = tile_sets.filter(uuid__in=filter_tile_set_uuid__in)

        return tile_sets, final_union

    def _get_user_geo_union(
        self, filter_tile_set_intersects_geometry: Optional[MultiPolygon] = None
    ) -> Optional[MultiPolygon]:
        if self.scoped_user_group:
            geo_zones = GeoZone.objects.filter(user_groups=self.scoped_user_group)
        else:
            geo_zones = GeoZone.objects.filter(
                user_groups__user_user_groups__user=self.user
            )

        if filter_tile_set_intersects_geometry:
            result = geo_zones.aggregate(
                union_geom=Intersection(
                    Union("geometry"), filter_tile_set_intersects_geometry
                )
            )["union_geom"]
        else:
            result = geo_zones.aggregate(union_geom=Union("geometry"))["union_geom"]

        if result is None or result.empty:
            return None

        return result


def get_tile_set_years_ago(
    tile_sets: List[TileSet], relative_years: int
) -> Optional[TileSet]:
    tile_set_years_ago = None
    # date.replace(year=...) raises on 29 February: year - relative_years is never a leap year
    date_years_ago = date_type.today() - relativedelta(years=relative_years)

    for tile_set in tile_sets:
        if tile_set.date <= date_years_ago:
            tile_set_years_ago = tile_set
            break

    return tile_set_years_ago
