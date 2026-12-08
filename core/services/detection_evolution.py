"""How an object evolved between the last two millésimes of its commune.

A millésime here is a BACKGROUND tile set the detection ran on (it holds detections):
imagery never analysed says nothing about what is or is not on the ground. Per commune,
the latest one and the one before it are compared:

- NEW: first seen on the latest millésime, the commune having an older one;
- DISAPPEARED: last seen on the previous millésime, on no later tile set;
- KNOWN: any other object of the latest millésime, those of a commune analysed once
  included (nothing to compare them with).

The map keeps its own rule for what « latest » shows (the last tile sets filter); these
sets narrow it (NEW, KNOWN) or add to it (DISAPPEARED).
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Dict, Iterable, List, Optional, Set, Tuple

from django.db.models import Exists, OuterRef, Q

from core.constants.collectivity import COMMUNE_LOOKUP_BY_LEVEL
from core.constants.control_plan import (
    CURRENT_DETECTION_TILE_SET_TYPES,
    EXCLUDED_TILE_SET_STATUSES,
)
from core.models.detection import Detection
from core.models.detection_object import DetectionObject
from core.models.geo_commune import GeoCommune
from core.models.tile_set import TileSetStatus, TileSetType
from core.repository.control_plan import is_new_object


class DetectionEvolution(str, Enum):
    KNOWN = "KNOWN"
    NEW = "NEW"
    DISAPPEARED = "DISAPPEARED"


DEFAULT_DETECTION_EVOLUTIONS = frozenset(
    {DetectionEvolution.KNOWN, DetectionEvolution.NEW}
)

# (commune id, epci id, department id, region id), the levels of COMMUNE_LOOKUP_BY_LEVEL
CommuneLevels = Tuple[int, Optional[int], Optional[int], Optional[int]]

COMMUNE_LEVELS_VALUES = ("id", "epci_id", "department_id", "department__region_id")


def parse_evolutions(value: Optional[str]) -> Set[DetectionEvolution]:
    if not value:
        return set(DEFAULT_DETECTION_EVOLUTIONS)

    return {
        DetectionEvolution(item)
        for item in value.split(",")
        if item in DetectionEvolution.__members__
    }


@dataclass
class Millesime:
    date: date
    # several tile sets may share a date (two departments of a region, say)
    tile_set_ids: List[int] = field(default_factory=list)


@dataclass
class _AnalysedTileSet:
    id: int
    date: date
    zones: Dict[str, Set[int]]

    def covers(self, commune: CommuneLevels) -> bool:
        # as the map's last tile sets filter: AND across the levels the tile set carries,
        # and a tile set carrying none of them (only custom zones) covers nothing
        levels = [level for level in COMMUNE_LOOKUP_BY_LEVEL if self.zones.get(level)]
        if not levels:
            return False

        commune_ids = dict(zip(COMMUNE_LOOKUP_BY_LEVEL, commune))
        return all(commune_ids[level] in self.zones[level] for level in levels)


def later_detection_exists() -> Exists:
    """On a detection: its object shows on a more recent tile set."""
    return Exists(
        Detection.objects.filter(
            detection_object_id=OuterRef("detection_object_id"),
            tile_set__date__gt=OuterRef("tile_set__date"),
            tile_set__tile_set_type__in=CURRENT_DETECTION_TILE_SET_TYPES,
        ).exclude(tile_set__tile_set_status__in=EXCLUDED_TILE_SET_STATUSES)
    )


class MillesimeTimeline:
    """The millésimes the user can see, per commune, most recent first."""

    def __init__(self, user, scoped_user_group=None, tile_sets_uuids=None):
        from core.permissions.tile_set import TileSetPermission

        queryset = TileSetPermission(
            user=user, scoped_user_group=scoped_user_group
        ).filter_(
            filter_tile_set_type_in=[TileSetType.BACKGROUND],
            filter_tile_set_status_in=[TileSetStatus.VISIBLE, TileSetStatus.HIDDEN],
            filter_uuid_in=(tile_sets_uuids or None),
            filter_has_collectivities=True,
        )
        queryset = queryset.filter(
            Exists(Detection.objects.filter(tile_set_id=OuterRef("pk")))
        )

        tile_sets: Dict[int, _AnalysedTileSet] = {}
        for tile_set_id, tile_set_date, zone_id, zone_type in queryset.values_list(
            "id", "date", "geo_zones__id", "geo_zones__geo_zone_type"
        ).distinct():
            tile_set = tile_sets.setdefault(
                tile_set_id,
                _AnalysedTileSet(id=tile_set_id, date=tile_set_date, zones={}),
            )
            if zone_id is not None:
                tile_set.zones.setdefault(zone_type, set()).add(zone_id)

        self._tile_sets = sorted(
            tile_sets.values(), key=lambda tile_set: tile_set.date, reverse=True
        )

    def millesimes(self, commune: CommuneLevels) -> List[Millesime]:
        millesimes: List[Millesime] = []
        for tile_set in self._tile_sets:
            if not tile_set.covers(commune):
                continue
            if not millesimes or millesimes[-1].date != tile_set.date:
                millesimes.append(Millesime(date=tile_set.date))
            millesimes[-1].tile_set_ids.append(tile_set.id)
        return millesimes


def communes_levels(communes) -> List[CommuneLevels]:
    return list(communes.values_list(*COMMUNE_LEVELS_VALUES))


def _or(qs: Iterable[Q]) -> Q:
    combined = None
    for q in qs:
        combined = q if combined is None else combined | q
    return combined if combined is not None else Q(pk__in=[])


def new_detections_q(
    timeline: MillesimeTimeline, communes: Iterable[CommuneLevels]
) -> Q:
    """Detections of objects seen on no earlier tile set, on a tile set more recent than
    their commune's first millésime. To combine with the map's last tile sets filter."""
    communes_by_first_date: Dict[date, List[int]] = defaultdict(list)
    for commune in communes:
        millesimes = timeline.millesimes(commune)
        if len(millesimes) >= 2:
            communes_by_first_date[millesimes[-1].date].append(commune[0])

    return Q(is_new_object()) & _or(
        Q(detection_object__commune_id__in=commune_ids, tile_set__date__gt=first_date)
        for first_date, commune_ids in communes_by_first_date.items()
    )


def disappeared_detections_q(
    timeline: MillesimeTimeline, communes: Iterable[CommuneLevels]
) -> Q:
    """Detections on their commune's previous millésime whose object shows on no later
    tile set."""
    communes_by_previous: Dict[Tuple[int, ...], List[int]] = defaultdict(list)
    for commune in communes:
        millesimes = timeline.millesimes(commune)
        if len(millesimes) >= 2:
            communes_by_previous[tuple(millesimes[1].tile_set_ids)].append(commune[0])

    return ~Q(later_detection_exists()) & _or(
        Q(tile_set_id__in=tile_set_ids, detection_object__commune_id__in=commune_ids)
        for tile_set_ids, commune_ids in communes_by_previous.items()
    )


class DetectionEvolutionService:
    @staticmethod
    def get_object_evolution(
        detection_object: DetectionObject,
        timeline: MillesimeTimeline,
    ) -> Optional[dict]:
        """The object's evolution for its sheet, with the millésimes it is read against.
        None when its commune has fewer than two millésimes: nothing to compare."""
        if detection_object.commune_id is None:
            return None

        commune = (
            GeoCommune.objects.filter(id=detection_object.commune_id)
            .values_list(*COMMUNE_LEVELS_VALUES)
            .first()
        )
        if commune is None:
            return None

        millesimes = timeline.millesimes(commune)
        if len(millesimes) < 2:
            return None

        latest, previous = millesimes[0], millesimes[1]
        detections = [
            (detection.tile_set_id, detection.tile_set.date)
            for detection in detection_object.detections.all()
            if detection.tile_set.tile_set_type in CURRENT_DETECTION_TILE_SET_TYPES
            and detection.tile_set.tile_set_status not in EXCLUDED_TILE_SET_STATUSES
        ]
        if not detections:
            return None

        last_seen = max(detection_date for _, detection_date in detections)
        first_seen = min(detection_date for _, detection_date in detections)

        if any(
            tile_set_id in previous.tile_set_ids and detection_date == last_seen
            for tile_set_id, detection_date in detections
        ):
            status = DetectionEvolution.DISAPPEARED
        elif last_seen < latest.date:
            # gone before the previous millésime, or seen in between only: neither
            # on the latest millésime nor among the disappeared
            return None
        elif first_seen >= latest.date:
            status = DetectionEvolution.NEW
        else:
            status = DetectionEvolution.KNOWN

        return {
            "status": status.value,
            "latest_millesime_date": latest.date,
            "previous_millesime_date": previous.date,
        }
