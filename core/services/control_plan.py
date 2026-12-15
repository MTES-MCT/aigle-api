"""Control plans: a group's plan over a period, built wave after wave (criteria → ranked
proposal → adjustments → validation that sets the objects « À contrôler »), then followed
up as the controls go on."""

import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Set, Tuple

from dateutil.relativedelta import relativedelta
from django.contrib.gis.geos import GeometryCollection
from django.db import OperationalError, connection, transaction
from django.db.models import Count, F, Max, Q, QuerySet
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from simple_history.utils import bulk_update_with_history

from core.constants.control_plan import (
    CONTROL_PLAN_HISTORY_CHANGE_REASON,
    DEFAULT_PARCEL_CRITERION,
    DEFAULT_SCORE_MIN,
    DEFAULT_SORT,
    MIN_WAITING_LIST_SIZE,
    PLAN_VALIDATION_STATUSES,
    PLANNABLE_CONTROL_STATUSES,
    PROPOSAL_STATEMENT_TIMEOUT_MS,
    ControlPlanFollowUpStatus,
    ControlPlanObjectState,
    ControlPlanParcelCriterion,
    ControlPlanParcelSection,
    ControlPlanSort,
)
from core.models.control_plan import (
    ControlPlan,
    ControlPlanParcel,
    ControlPlanParcelObject,
    ControlPlanParcelStatus,
    ControlPlanStatus,
    ControlPlanWave,
    ControlPlanWaveStatus,
)
from core.models.detection import Detection
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionData,
    DetectionPrescriptionStatus,
    DetectionValidationStatus,
)
from core.models.detection_object import DetectionObject
from core.models.geo_commune import GeoCommune
from core.models.geo_epci import GeoEpci
from core.models.geo_zone import GeoZone, GeoZoneType
from core.models.geo_custom_zone import GeoCustomZone
from core.models.object_type import ObjectType
from core.models.object_type_category import ObjectTypeCategoryObjectTypeStatus
from core.models.parcel import Parcel
from core.models.user import User
from core.models.user_group import UserGroup, UserGroupType
from core.permissions.control_plan import ControlPlanPermission
from core.permissions.detection import DetectionPermission
from core.permissions.user import UserPermission
from core.repository.control_plan import (
    EligibilityCriteria,
    current_detections,
    eligible_detections,
    exclude_prescribed,
    first_millesime_dates,
    first_seen_date,
    follow_up_annotations,
    in_zones,
    is_new_object,
    parcels_with_authorization,
    parcels_with_official_report,
    score_at_least,
    territory_communes,
    visible_current_detections,
    zone_memberships,
)
from core.utils.cache import invalidate_count_caches
from core.utils.exceptions import Conflict
from core.utils.string import normalize

# the ids shown with a parcel to open it on the map
MAX_DETECTION_OBJECT_UUIDS = 50

DETECTION_DATA_SWITCHED_FIELDS = [
    "detection_control_status",
    # set_detection_control_status cascades to these two: bulk_update must write them
    "detection_validation_status",
    "detection_prescription_status",
    "user_last_update",
    # bulk_update skips auto_now
    "updated_at",
]

CLOSED_PLAN_MESSAGE = "Ce plan de contrôle est clôturé"
NOT_A_DRAFT_MESSAGE = "Cette vague a déjà été validée"
DROPPED_DRAFT_MESSAGE = "Cette proposition a été abandonnée entre-temps"
PLAN_IN_PREPARATION_MESSAGE = "Ce plan de contrôle est en préparation : une parcelle s'y ajoute une fois le plan validé"
ALREADY_PLANNED_MESSAGE = "Cette parcelle est déjà dans le plan de contrôle"
NOTHING_TO_CONTROL_MESSAGE = (
    "Aucun objet de cette parcelle ne peut passer « À contrôler »"
)

OUT_OF_PLAN_ORIGINS_ORDER = {
    "CLOSED_PLAN": 0,
    "OTHER_GROUP_PLAN": 1,
    "NONE": 2,
}


class ProposalTimeout(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "Le calcul de la proposition a pris trop de temps : réduisez le périmètre ou "
        "le nombre de zones à enjeux, puis réessayez."
    )
    default_code = "control_plan_proposal_timeout"


def _invalidate_counts_on_commit():
    # the controlPlan filter reads plan rows the count cache key (the SQL) does not show
    transaction.on_commit(invalidate_count_caches)


def group_zones(user_group: UserGroup) -> QuerySet[GeoCustomZone]:
    return GeoCustomZone.objects.active().filter(
        user_groups_custom_geo_zones=user_group
    )


def plan_object_types(
    user: User,
    request_scoped_user_group: Optional[UserGroup],
    user_group: UserGroup,
) -> List[Tuple[ObjectType, ObjectTypeCategoryObjectTypeStatus]]:
    """The object types of the plan's group, shared by all its members. A group without
    object type categories (many today) falls back to the caller's types, as on the map."""
    return (
        UserPermission(
            user=user, scoped_user_group=user_group
        ).get_user_object_types_with_status()
        or UserPermission(
            user=user, scoped_user_group=request_scoped_user_group
        ).get_user_object_types_with_status()
    )


# ----------------------------------------------------------------------- criteria


COLLECTIVITY_TYPES = [GeoZoneType.COMMUNE, GeoZoneType.EPCI]


def serialize_collectivity(zone: GeoZone) -> dict:
    """A plan's commune or EPCI, with the code that tells two namesakes apart."""
    # a GeoZone row reaches its child's code through the parent link
    if zone.geo_zone_type == GeoZoneType.COMMUNE:
        code = getattr(zone, "iso_code", None) or zone.geocommune.iso_code
    else:
        code = getattr(zone, "siren_code", None) or zone.geoepci.siren_code
    return {
        "uuid": zone.uuid,
        "name": zone.name,
        "code": code,
        "geo_zone_type": zone.geo_zone_type,
    }


def collectivity_commune_ids(
    user_group: UserGroup, collectivity: Optional[GeoZone]
) -> List[int]:
    """The communes of a plan's collectivity inside the group's territory: an EPCI
    straddling it keeps its communes inside."""
    if collectivity is None:
        return []
    communes = territory_communes(user_group)
    if collectivity.geo_zone_type == GeoZoneType.EPCI:
        communes = communes.filter(epci_id=collectivity.id)
    else:
        communes = communes.filter(id=collectivity.id)
    return sorted(communes.values_list("id", flat=True))


def resolve_collectivity(user_group: UserGroup, collectivity_uuid) -> GeoZone:
    """A commune or an EPCI the group's plan may run on. Raises a 400."""
    collectivity = GeoZone.objects.filter(
        uuid=collectivity_uuid, geo_zone_type__in=COLLECTIVITY_TYPES, deleted=False
    ).first()
    if collectivity is None or not collectivity_commune_ids(user_group, collectivity):
        raise ValidationError(
            {
                "collectivity_uuid": [
                    "Cette commune ou cet EPCI ne fait pas partie du territoire du groupe"
                ]
            }
        )
    return collectivity


def _resolve_zone_groups(
    criteria: dict, user_group: UserGroup, errors: dict
) -> List[List[int]]:
    groups = [[str(uuid) for uuid in group] for group in criteria["custom_zone_groups"]]
    requested = {uuid for group in groups for uuid in group}
    zone_ids = {
        str(uuid): zone_id
        for uuid, zone_id in group_zones(user_group)
        .filter(uuid__in=requested)
        .values_list("uuid", "id")
    }
    if len(zone_ids) != len(requested):
        errors["custom_zone_groups"] = [
            "Une des zones à enjeux choisies est désactivée ou n'est pas ouverte au groupe"
        ]

    return [[zone_ids[uuid] for uuid in group if uuid in zone_ids] for group in groups]


def resolve_criteria(
    criteria: dict,
    user: User,
    request_scoped_user_group: Optional[UserGroup],
    user_group: UserGroup,
    commune_ids: List[int],
) -> EligibilityCriteria:
    """The stored criteria on the plan's communes, checked against the group as it is now
    (a zone may have been deactivated since). Raises a 400 keyed under `criteria`."""
    errors = {}
    zone_groups = _resolve_zone_groups(criteria, user_group, errors)

    allowed = {
        str(object_type.uuid)
        for object_type, _ in plan_object_types(
            user, request_scoped_user_group, user_group
        )
    }
    object_type_uuids = [
        str(uuid) for uuid in criteria["object_types_uuids"] if str(uuid) in allowed
    ]
    if not object_type_uuids:
        errors["object_types_uuids"] = [
            "Aucun des types d'objets choisis n'est ouvert au groupe"
        ]

    if errors:
        raise ValidationError({"criteria": errors})

    return EligibilityCriteria(
        commune_ids=commune_ids,
        object_type_uuids=object_type_uuids,
        zone_groups=zone_groups,
        official_report_parcels=criteria.get(
            "official_report_parcels", DEFAULT_PARCEL_CRITERION
        ),
        authorized_parcels=criteria.get("authorized_parcels", DEFAULT_PARCEL_CRITERION),
        # a wave stored before the single sort has none
        sort=(
            criteria["sort"]
            if criteria.get("sort") in ControlPlanSort.values
            else DEFAULT_SORT
        ),
    )


def _zone_groups_of(user_group: UserGroup) -> List[List[int]]:
    """The group's zones à enjeux grouped as the map layers are: one per category, an
    uncategorized zone alone."""
    zone_groups: Dict[str, List[int]] = {}
    for zone_id, category_id in (
        group_zones(user_group)
        .order_by("name", "id")
        .values_list("id", "geo_custom_zone_category_id")
    ):
        key = f"category-{category_id}" if category_id else f"zone-{zone_id}"
        zone_groups.setdefault(key, []).append(zone_id)
    return list(zone_groups.values())


def manual_criteria(
    user: User,
    request_scoped_user_group: Optional[UserGroup],
    user_group: UserGroup,
    commune_ids: Optional[List[int]] = None,
) -> EligibilityCriteria:
    """A parcel an agent adds by hand: its objects to treat, as a wave sees them, but in
    or out of the zones à enjeux and whatever the parcel holds (a procedure, an
    authorization): the agent picked it."""
    return EligibilityCriteria(
        commune_ids=commune_ids,
        object_type_uuids=[
            str(object_type.uuid)
            for object_type, _ in plan_object_types(
                user, request_scoped_user_group, user_group
            )
        ],
        zone_groups=_zone_groups_of(user_group),
        official_report_parcels=ControlPlanParcelCriterion.ANY,
        authorized_parcels=ControlPlanParcelCriterion.ANY,
        sort=DEFAULT_SORT,
        zones_required=False,
    )


# ----------------------------------------------------------------------- proposal


@dataclass
class _CandidateObject:
    uuid: str
    object_type_id: int
    detection_data_id: int
    validation_status: str
    is_new: bool
    # the date of the first millésime the object shows on
    first_seen: Optional[date] = None
    # from today on, only computed for the PRESCRIPTION_SOON sort
    prescription_date: Optional[date] = None


@dataclass
class _ParcelCandidate:
    parcel_id: int
    objects: Dict[int, _CandidateObject] = field(default_factory=dict)
    zone_groups: Set[int] = field(default_factory=set)

    @property
    def last_seen_object_date(self) -> Optional[date]:
        """When its most recently seen object first showed."""
        dates = [obj.first_seen for obj in self.objects.values() if obj.first_seen]
        return max(dates) if dates else None

    @property
    def prescription_date(self) -> Optional[date]:
        """The nearest estimated prescription among its objects."""
        dates = [
            obj.prescription_date
            for obj in self.objects.values()
            if obj.prescription_date is not None
        ]
        return min(dates) if dates else None

    @property
    def new_objects_count(self) -> int:
        return sum(1 for obj in self.objects.values() if obj.is_new)

    @property
    def unverified_objects_count(self) -> int:
        return sum(
            1
            for obj in self.objects.values()
            if obj.validation_status == DetectionValidationStatus.DETECTED_NOT_VERIFIED
        )


def _collect_candidates(
    user: User,
    user_group: UserGroup,
    criteria: EligibilityCriteria,
    control_plan: Optional[ControlPlan],
    parcel_ids: Optional[List[int]] = None,
    ranked_draft_id: Optional[int] = None,
) -> Dict[int, _ParcelCandidate]:
    detections = eligible_detections(
        user,
        user_group,
        criteria,
        control_plan=control_plan,
        parcel_ids=parcel_ids,
        ranked_draft_id=ranked_draft_id,
    )
    with_prescription = criteria.sort == ControlPlanSort.PRESCRIPTION_SOON
    detections = detections.annotate(
        is_new=is_new_object(), first_seen=first_seen_date()
    )
    fields = [
        "detection_object__parcel_id",
        "detection_object_id",
        "detection_object__uuid",
        "detection_object__object_type_id",
        "detection_data_id",
        "detection_data__detection_validation_status",
        "is_new",
        "first_seen",
    ]
    if with_prescription:
        fields += [
            "detection_object__parcel__commune_id",
            "detection_object__object_type__prescription_duration_years",
        ]

    candidates: Dict[int, _ParcelCandidate] = {}
    # (object, commune, first seen, prescription duration) of the prescriptible objects
    prescriptible = []
    for row in detections.values_list(*fields).iterator(chunk_size=5000):
        (
            parcel_id,
            object_id,
            object_uuid,
            object_type_id,
            detection_data_id,
            validation_status,
            is_new,
            first_seen,
        ) = row[:8]
        obj = _CandidateObject(
            uuid=str(object_uuid),
            object_type_id=object_type_id,
            detection_data_id=detection_data_id,
            validation_status=validation_status,
            is_new=is_new,
            first_seen=first_seen,
        )
        candidates.setdefault(parcel_id, _ParcelCandidate(parcel_id)).objects[
            object_id
        ] = obj
        if with_prescription:
            commune_id, duration_years = row[8:]
            if duration_years and first_seen and commune_id:
                prescriptible.append((obj, commune_id, first_seen, duration_years))

    if not candidates:
        return {}

    if prescriptible:
        _set_prescription_dates(prescriptible)

    group_by_zone = {
        zone_id: index
        for index, group in enumerate(criteria.zone_groups)
        for zone_id in group
    }
    parcel_by_object = {
        object_id: candidate.parcel_id
        for candidate in candidates.values()
        for object_id in candidate.objects
    }
    object_ids = list(parcel_by_object)
    for start in range(0, len(object_ids), 10000):
        for object_id, zone_id in zone_memberships(
            object_ids[start : start + 10000], criteria.zone_ids
        ):
            candidates[parcel_by_object[object_id]].zone_groups.add(
                group_by_zone[zone_id]
            )

    kept = set(candidates)
    for mode, parcels_with in (
        (criteria.official_report_parcels, parcels_with_official_report),
        (criteria.authorized_parcels, parcels_with_authorization),
    ):
        if mode == ControlPlanParcelCriterion.WITHOUT:
            kept -= parcels_with(kept)
        elif mode == ControlPlanParcelCriterion.WITH:
            kept &= parcels_with(kept)

    return {
        parcel_id: candidate
        for parcel_id, candidate in candidates.items()
        if parcel_id in kept
    }


def _manual_candidate(
    user: User,
    request_scoped_user_group: Optional[UserGroup],
    user_group: UserGroup,
    parcel_id: int,
) -> Tuple[Optional[_ParcelCandidate], EligibilityCriteria]:
    """The parcel's objects an agent adding it by hand would put « À contrôler ». The
    exclusions and removals of the plan do not stop it: the agent asks for it."""
    criteria = manual_criteria(user, request_scoped_user_group, user_group)
    candidates = _collect_candidates(
        user, user_group, criteria, control_plan=None, parcel_ids=[parcel_id]
    )
    return candidates.get(parcel_id), criteria


def _set_prescription_dates(prescriptible) -> None:
    """Built when first seen, at the latest: the prescription is estimated from there,
    for the objects whose appearance was seen (an older millésime showed the place
    without them). Kept from today on: a date already past is not « soon »."""
    today = timezone.localdate()
    first_millesimes = first_millesime_dates(
        {commune_id for _, commune_id, _, _ in prescriptible}
    )
    for obj, commune_id, first_seen, duration_years in prescriptible:
        first_millesime = first_millesimes.get(commune_id)
        if first_millesime is None or first_seen <= first_millesime:
            continue
        prescription_date = first_seen + relativedelta(years=duration_years)
        if prescription_date >= today:
            obj.prescription_date = prescription_date


@dataclass
class _ParcelInfo:
    id_parcellaire: str
    prefix: str
    section: str
    num_parcel: int
    commune_id: Optional[int]
    commune_name: Optional[str]
    contenance: int


def _parcel_infos(parcel_ids) -> Dict[int, _ParcelInfo]:
    parcel_ids = list(parcel_ids)
    infos = {}
    for start in range(0, len(parcel_ids), 10000):
        for row in Parcel.objects.filter(
            id__in=parcel_ids[start : start + 10000]
        ).values_list(
            "id",
            "id_parcellaire",
            "prefix",
            "section",
            "num_parcel",
            "commune_id",
            "commune__name",
            "contenance",
        ):
            infos[row[0]] = _ParcelInfo(*row[1:])
    return infos


def _eligible_parcels(
    user: User,
    user_group: UserGroup,
    criteria: EligibilityCriteria,
    control_plan: Optional[ControlPlan],
    ranked_draft_id: Optional[int] = None,
) -> Tuple[Dict[int, _ParcelCandidate], Dict[int, _ParcelInfo]]:
    """The parcels a wave computed now ranks, shared by the proposal and its live count."""
    candidates = _collect_candidates(
        user, user_group, criteria, control_plan, ranked_draft_id=ranked_draft_id
    )
    infos = _parcel_infos(candidates.keys())
    return {
        parcel_id: candidate
        for parcel_id, candidate in candidates.items()
        if parcel_id in infos
    }, infos


@contextmanager
def _proposal_statement_timeout():
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET LOCAL statement_timeout = %s",
                    [PROPOSAL_STATEMENT_TIMEOUT_MS],
                )
            yield
    except OperationalError as error:
        if "statement timeout" in str(error):
            raise ProposalTimeout()
        raise


def _rank(
    candidates: Dict[int, _ParcelCandidate],
    infos: Dict[int, _ParcelInfo],
    criteria: EligibilityCriteria,
) -> List[_ParcelCandidate]:
    """By the sort, its tie broken by the other value it names."""

    def key(candidate: _ParcelCandidate):
        info = infos[candidate.parcel_id]
        objects_count = -len(candidate.objects)
        last_seen = candidate.last_seen_object_date
        # the most recent first, the undated after
        recency = -last_seen.toordinal() if last_seen else 0
        if criteria.sort == ControlPlanSort.RECENT_DETECTION:
            values = [recency, objects_count]
        elif criteria.sort == ControlPlanSort.PRESCRIPTION_SOON:
            # the nearest first, the parcels without one after
            prescription_date = candidate.prescription_date
            values = [
                prescription_date.toordinal()
                if prescription_date
                else date.max.toordinal(),
                objects_count,
            ]
        else:
            values = [objects_count, recency]

        # the cadastral order breaks the remaining ties, the id makes it total
        values.extend(
            [
                (info.commune_name or "").lower(),
                info.section,
                info.prefix,
                info.num_parcel,
                candidate.parcel_id,
            ]
        )
        return values

    return sorted(candidates.values(), key=key)


def _zone_group_names(zone_groups: List[List[int]]) -> List[str]:
    zones = {
        zone.id: zone
        for zone in GeoCustomZone.objects.filter(
            id__in=[zone_id for group in zone_groups for zone_id in group]
        ).select_related("geo_custom_zone_category")
    }

    names = []
    for group in zone_groups:
        zone = zones.get(group[0]) if group else None
        if zone is None:
            names.append("")
        elif zone.geo_custom_zone_category:
            names.append(zone.geo_custom_zone_category.name)
        else:
            names.append(zone.name)
    return names


def _summary(
    candidate: _ParcelCandidate,
    object_types: Dict[int, ObjectType],
    zone_group_names: List[str],
) -> dict:
    counts = Counter(obj.object_type_id for obj in candidate.objects.values())
    return {
        "zone_names": [
            zone_group_names[index] for index in sorted(candidate.zone_groups)
        ],
        "object_types": [
            {
                "uuid": str(object_types[object_type_id].uuid),
                "name": object_types[object_type_id].name,
                "color": object_types[object_type_id].color,
                "count": count,
            }
            for object_type_id, count in sorted(
                counts.items(),
                key=lambda item: (-item[1], object_types[item[0]].name),
            )
        ],
        "detection_object_uuids": [obj.uuid for obj in candidate.objects.values()][
            :MAX_DETECTION_OBJECT_UUIDS
        ],
        "prescription_date": (
            candidate.prescription_date.isoformat()
            if candidate.prescription_date
            else None
        ),
    }


def _object_types_of(candidates) -> Dict[int, ObjectType]:
    type_ids = {
        obj.object_type_id
        for candidate in candidates
        for obj in candidate.objects.values()
    }
    return {
        object_type.id: object_type
        for object_type in ObjectType.objects.filter(id__in=type_ids)
    }


def _apply_candidate(
    row: ControlPlanParcel,
    candidate: _ParcelCandidate,
    object_types: Dict[int, ObjectType],
    zone_group_names: List[str],
) -> None:
    row.objects_count = len(candidate.objects)
    row.new_objects_count = candidate.new_objects_count
    row.unverified_objects_count = candidate.unverified_objects_count
    row.summary = _summary(candidate, object_types, zone_group_names)


def _serialize_object(detection: Detection) -> dict:
    """An object of a plan's parcel drawn as the map draws it, with its control status."""
    object_type = detection.detection_object.object_type
    return {
        "uuid": str(detection.detection_object.uuid),
        "detection_uuid": str(detection.uuid),
        "object_type": {
            "uuid": str(object_type.uuid),
            "name": object_type.name,
            "color": object_type.color,
        },
        "control_status": detection.detection_data.detection_control_status,
        "geometry": json.loads(detection.geometry.geojson),
    }


# Every write locks in the same order, plan then wave then rows, so two of them never
# deadlock: one plan lock serializes all the writes of a plan.


def _split_proposals(
    wave: ControlPlanWave, queryset: Optional[QuerySet] = None
) -> Tuple[QuerySet, QuerySet]:
    """The proposed parcels of a draft and its waiting list: the first ones of the ranking,
    as many as asked, plus those an agent pulled from the waiting list on top of them."""
    proposals = (ControlPlanParcel.objects if queryset is None else queryset).filter(
        wave=wave, control_plan_parcel_status=ControlPlanParcelStatus.PROPOSED
    )
    ranks = list(
        proposals.filter(added_by_agent=False)
        .order_by("rank")
        .values_list("rank", flat=True)[wave.parcels_count - 1 : wave.parcels_count]
    )
    if not ranks:
        # fewer proposals than asked: all are proposed, none waits
        return proposals, proposals.none()

    return (
        proposals.filter(Q(added_by_agent=True) | Q(rank__lte=ranks[0])),
        proposals.filter(added_by_agent=False, rank__gt=ranks[0]),
    )


def _lock_active_plan(control_plan_id: int) -> ControlPlan:
    control_plan = (
        ControlPlan.objects.select_for_update(of=("self",))
        .select_related("user_group")
        .get(pk=control_plan_id)
    )
    # deleted while this request waited for the lock: its status stays ACTIVE
    if (
        control_plan.deleted
        or control_plan.control_plan_status != ControlPlanStatus.ACTIVE
    ):
        raise Conflict(CLOSED_PLAN_MESSAGE)
    return control_plan


def _lock_draft_wave(wave_id: int) -> ControlPlanWave:
    control_plan_id = (
        ControlPlanWave.objects.filter(pk=wave_id)
        .values_list("control_plan_id", flat=True)
        .first()
    )
    if control_plan_id is None:
        raise Conflict(DROPPED_DRAFT_MESSAGE)
    control_plan = _lock_active_plan(control_plan_id)

    wave = ControlPlanWave.objects.select_for_update().filter(pk=wave_id).first()
    if wave is None:
        # dropped while this request waited for the lock
        raise Conflict(DROPPED_DRAFT_MESSAGE)
    if wave.control_plan_wave_status != ControlPlanWaveStatus.DRAFT:
        raise Conflict(NOT_A_DRAFT_MESSAGE)
    wave.control_plan = control_plan
    return wave


def _lock_switchable(
    candidates: Dict[int, _ParcelCandidate],
    user: User,
    request_scoped_user_group: Optional[UserGroup],
) -> Dict[int, DetectionData]:
    """The detection data of the candidates, locked then read again: an agent may have
    controlled, validated or prescribed one of them meanwhile, or another group's plan
    taken it. The candidates keep the objects the caller may switch « À contrôler » now."""
    detection_data_ids = [
        obj.detection_data_id
        for candidate in candidates.values()
        for obj in candidate.objects.values()
    ]
    detection_datas = {
        detection_data.id: detection_data
        for detection_data in DetectionData.objects.select_for_update()
        .filter(id__in=detection_data_ids)
        .order_by("id")
    }
    plannable_ids = [
        detection_data_id
        for detection_data_id, detection_data in detection_datas.items()
        if detection_data.detection_control_status in PLANNABLE_CONTROL_STATUSES
        and detection_data.detection_validation_status in PLAN_VALIDATION_STATUSES
        and detection_data.detection_prescription_status
        != DetectionPrescriptionStatus.PRESCRIBED
    ]
    switchable_ids = set(
        DetectionPermission(user=user, scoped_user_group=request_scoped_user_group)
        .writable_detections(
            Detection.objects.filter(detection_data_id__in=plannable_ids)
        )
        .values_list("detection_data_id", flat=True)
    )

    for candidate in candidates.values():
        candidate.objects = {
            object_id: obj
            for object_id, obj in candidate.objects.items()
            if obj.detection_data_id in switchable_ids
        }
    return detection_datas


def _switch_objects(
    row: ControlPlanParcel,
    candidate: _ParcelCandidate,
    detection_datas: Dict[int, DetectionData],
    user: User,
    now,
) -> Tuple[List[ControlPlanParcelObject], List[DetectionData]]:
    """The objects of a parcel the plan takes set « À contrôler »: the rows keeping what a
    removal restores, and the detection data to write."""
    plan_objects = []
    detection_datas_to_update = []
    for object_id, obj in candidate.objects.items():
        detection_data = detection_datas[obj.detection_data_id]
        previous = (
            detection_data.detection_control_status,
            detection_data.detection_validation_status,
        )
        plan_objects.append(
            ControlPlanParcelObject(
                control_plan_parcel=row,
                detection_object_id=object_id,
                previous_control_status=previous[0],
                previous_validation_status=previous[1],
            )
        )
        # « Non vérifié » turns « Suspect », « À contrôler » already or not
        detection_data.set_detection_control_status(DetectionControlStatus.TO_CONTROL)
        if previous == (
            detection_data.detection_control_status,
            detection_data.detection_validation_status,
        ):
            continue
        detection_data.user_last_update = user
        detection_data.updated_at = now
        detection_datas_to_update.append(detection_data)

    return plan_objects, detection_datas_to_update


def _write_switched(detection_datas_to_update: List[DetectionData], user: User):
    bulk_update_with_history(
        detection_datas_to_update,
        DetectionData,
        DETECTION_DATA_SWITCHED_FIELDS,
        batch_size=500,
        default_user=user,
        default_change_reason=CONTROL_PLAN_HISTORY_CHANGE_REASON,
    )


class ControlPlanWaveService:
    @staticmethod
    def create(
        control_plan: ControlPlan,
        criteria: dict,
        parcels_count: int,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> ControlPlanWave:
        with transaction.atomic():
            control_plan = _lock_active_plan(control_plan.pk)
            if control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ).exists():
                raise Conflict(
                    "Une proposition est déjà en préparation pour ce plan de contrôle"
                )

            number = (
                control_plan.waves.aggregate(number=Max("number"))["number"] or 0
            ) + 1
            wave = ControlPlanWave.objects.create(
                control_plan=control_plan,
                number=number,
                criteria=criteria,
                parcels_count=parcels_count,
                created_by=user,
            )
            ControlPlanWaveService._compute(wave, user, request_scoped_user_group)

        return wave

    @staticmethod
    def update(
        wave: ControlPlanWave,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
        criteria: Optional[dict] = None,
        parcels_count: Optional[int] = None,
    ) -> ControlPlanWave:
        with transaction.atomic():
            wave = _lock_draft_wave(wave.pk)
            if criteria is not None:
                wave.criteria = criteria
            if parcels_count is not None:
                wave.parcels_count = parcels_count
            wave.save()
            ControlPlanWaveService._compute(wave, user, request_scoped_user_group)

        return wave

    @staticmethod
    def delete_draft(wave: ControlPlanWave) -> None:
        with transaction.atomic():
            wave = _lock_draft_wave(wave.pk)
            ControlPlanWaveService._drop_draft(wave)

    @staticmethod
    def _drop_draft(wave: ControlPlanWave) -> None:
        ControlPlanParcel.objects.filter(
            wave=wave, control_plan_parcel_status=ControlPlanParcelStatus.PROPOSED
        ).delete()
        # its exclusions stay with the plan (wave SET_NULL)
        wave.delete()

    @staticmethod
    def _compute(
        wave: ControlPlanWave,
        user: User,
        request_scoped_user_group: Optional[UserGroup],
    ) -> None:
        """Ranks every eligible parcel and stores the first ones as the proposal: as many as
        asked, plus a waiting list that refills the proposal when a parcel is excluded.

        The parcels excluded from this draft are ranked with them, so a restored one comes
        back at its place in this computation; those no longer eligible go last."""
        control_plan = wave.control_plan
        user_group = control_plan.user_group
        criteria = resolve_criteria(
            wave.criteria,
            user,
            request_scoped_user_group,
            user_group,
            collectivity_commune_ids(user_group, control_plan.collectivity),
        )

        with _proposal_statement_timeout():
            proposals = ControlPlanParcel.objects.filter(
                wave=wave,
                control_plan_parcel_status=ControlPlanParcelStatus.PROPOSED,
            )
            added_parcel_ids = set(
                proposals.filter(added_by_agent=True).values_list(
                    "parcel_id", flat=True
                )
            )
            proposals.delete()

            excluded_rows = list(
                ControlPlanParcel.objects.filter(
                    wave=wave,
                    control_plan_parcel_status=ControlPlanParcelStatus.EXCLUDED,
                )
            )
            excluded_by_parcel = {
                row.parcel_id: row for row in excluded_rows if row.parcel_id
            }

            candidates, infos = _eligible_parcels(
                user, user_group, criteria, control_plan, ranked_draft_id=wave.id
            )
            ranked = _rank(candidates, infos, criteria)
            proposable = [
                candidate
                for candidate in ranked
                if candidate.parcel_id not in excluded_by_parcel
            ]
            stored_ids = {
                candidate.parcel_id
                for candidate in proposable[
                    : wave.parcels_count
                    + max(wave.parcels_count, MIN_WAITING_LIST_SIZE)
                ]
            }
            # the parcels an agent added stay added while eligible, unless the ranking
            # now proposes them anyway
            ranked_in_ids = {
                candidate.parcel_id for candidate in proposable[: wave.parcels_count]
            }
            still_added_ids = {
                candidate.parcel_id
                for candidate in proposable
                if candidate.parcel_id in added_parcel_ids
                and candidate.parcel_id not in ranked_in_ids
            }
            stored_ids |= still_added_ids

            object_types = _object_types_of(
                candidate
                for candidate in ranked
                if candidate.parcel_id in stored_ids
                or candidate.parcel_id in excluded_by_parcel
            )
            zone_group_names = _zone_group_names(criteria.zone_groups)
            rows = []
            reranked = set()
            for index, candidate in enumerate(ranked):
                excluded_row = excluded_by_parcel.get(candidate.parcel_id)
                if excluded_row is not None:
                    row = excluded_row
                    reranked.add(row.pk)
                elif candidate.parcel_id in stored_ids:
                    info = infos[candidate.parcel_id]
                    row = ControlPlanParcel(
                        control_plan=control_plan,
                        wave=wave,
                        parcel_id=candidate.parcel_id,
                        id_parcellaire=info.id_parcellaire,
                        prefix=info.prefix,
                        section=info.section,
                        num_parcel=info.num_parcel,
                        commune_id=info.commune_id,
                        control_plan_parcel_status=ControlPlanParcelStatus.PROPOSED,
                        added_by_agent=candidate.parcel_id in still_added_ids,
                    )
                    rows.append(row)
                else:
                    continue
                row.rank = index + 1
                _apply_candidate(row, candidate, object_types, zone_group_names)

            no_longer_eligible = [
                row for row in excluded_rows if row.pk not in reranked
            ]
            for offset, row in enumerate(no_longer_eligible):
                row.rank = len(ranked) + offset + 1

            ControlPlanParcel.objects.bulk_create(rows, batch_size=1000)
            ControlPlanParcel.objects.bulk_update(
                excluded_rows,
                [
                    "rank",
                    "objects_count",
                    "new_objects_count",
                    "unverified_objects_count",
                    "summary",
                ],
                batch_size=500,
            )

            wave.eligible_parcels_count = len(proposable)
            wave.computed_at = timezone.now()
            wave.save(
                update_fields=[
                    "eligible_parcels_count",
                    "computed_at",
                    "updated_at",
                ]
            )

    @staticmethod
    def eligible_count(
        user_group: UserGroup,
        collectivity: GeoZone,
        control_plan: Optional[ControlPlan],
        criteria: dict,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> dict:
        """What a wave computed now with these criteria would find eligible, for the plan
        being prepared or one still to create. Stores nothing: the draft's proposed rows,
        which a recompute replaces, take no parcel."""
        if (
            control_plan is not None
            and control_plan.control_plan_status != ControlPlanStatus.ACTIVE
        ):
            raise Conflict(CLOSED_PLAN_MESSAGE)

        resolved = resolve_criteria(
            criteria,
            user,
            request_scoped_user_group,
            user_group,
            collectivity_commune_ids(user_group, collectivity),
        )
        with _proposal_statement_timeout():
            candidates, _ = _eligible_parcels(user, user_group, resolved, control_plan)

        return {
            "eligible_parcels_count": len(candidates),
            "eligible_objects_count": sum(
                len(candidate.objects) for candidate in candidates.values()
            ),
        }

    @staticmethod
    def proposal_summary(wave: ControlPlanWave) -> dict:
        excluded_count = ControlPlanParcel.objects.filter(
            control_plan_id=wave.control_plan_id,
            control_plan_parcel_status=ControlPlanParcelStatus.EXCLUDED,
        ).count()

        if wave.control_plan_wave_status == ControlPlanWaveStatus.VALIDATED:
            rows = list(
                ControlPlanParcel.objects.filter(
                    wave=wave,
                    control_plan_parcel_status__in=[
                        ControlPlanParcelStatus.PLANNED,
                        ControlPlanParcelStatus.REMOVED,
                    ],
                ).values_list("objects_count", "unverified_objects_count")
            )
            waiting_count = 0
            added_count = 0
        else:
            proposed, waiting = _split_proposals(wave)
            rows = list(
                proposed.values_list("objects_count", "unverified_objects_count")
            )
            waiting_count = waiting.count()
            added_count = proposed.filter(added_by_agent=True).count()

        return {
            "proposed_count": len(rows),
            "waiting_count": waiting_count,
            "added_count": added_count,
            "excluded_count": excluded_count,
            "objects_count": sum(objects for objects, _ in rows),
            "unverified_objects_count": sum(unverified for _, unverified in rows),
        }

    @staticmethod
    def validate(
        wave: ControlPlanWave,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> dict:
        """Sets the eligible objects of the proposed parcels « À contrôler » (those already
        so join the plan as they are). Objects the caller may not edit are left out; a
        parcel left with none is skipped."""
        with transaction.atomic():
            wave = _lock_draft_wave(wave.pk)
            control_plan = wave.control_plan
            # Taken after the plan and the wave: the validations of the group's plans
            # run one after the other, so two of them never plan the same parcel.
            # no_key: rows referencing the group (a new member, a new plan) do not wait.
            user_group = UserGroup.objects.select_for_update(no_key=True).get(
                pk=control_plan.user_group_id
            )

            proposed, _ = _split_proposals(wave)
            selected = list(
                proposed.annotate(commune_name=F("commune__name")).order_by("rank")
            )
            criteria = resolve_criteria(
                wave.criteria,
                user,
                request_scoped_user_group,
                user_group,
                collectivity_commune_ids(user_group, control_plan.collectivity),
            )
            # the proposal may be days old: what is eligible now decides
            candidates = _collect_candidates(
                user,
                user_group,
                criteria,
                control_plan,
                parcel_ids=[row.parcel_id for row in selected if row.parcel_id],
            )

            detection_datas = _lock_switchable(
                candidates, user, request_scoped_user_group
            )

            now = timezone.now()
            object_types = _object_types_of(candidates.values())
            zone_group_names = _zone_group_names(criteria.zone_groups)
            detection_datas_to_update = []
            plan_objects = []
            planned = []
            skipped = []

            for row in selected:
                candidate = candidates.get(row.parcel_id)
                if candidate is None or not candidate.objects:
                    skipped.append(row)
                    continue

                row_objects, row_updates = _switch_objects(
                    row, candidate, detection_datas, user, now
                )
                plan_objects += row_objects
                detection_datas_to_update += row_updates

                _apply_candidate(row, candidate, object_types, zone_group_names)
                # the place in the validated list: the exclusions left holes in the ranking
                row.rank = len(planned) + 1
                row.control_plan_parcel_status = ControlPlanParcelStatus.PLANNED
                row.status_changed_by = user
                row.status_changed_at = now
                row.updated_at = now
                planned.append(row)

            if not planned:
                # rolled back: the draft stays, to be recomputed
                raise Conflict(
                    "Plus aucune parcelle de la proposition ne peut passer à contrôler : modifiez les critères pour la recalculer"
                )

            _write_switched(detection_datas_to_update, user)
            ControlPlanParcel.objects.bulk_update(
                planned,
                [
                    "rank",
                    "control_plan_parcel_status",
                    "status_changed_by",
                    "status_changed_at",
                    "objects_count",
                    "new_objects_count",
                    "unverified_objects_count",
                    "summary",
                    "updated_at",
                ],
                batch_size=500,
            )
            ControlPlanParcelObject.objects.bulk_create(plan_objects, batch_size=1000)
            # the skipped parcels and the waiting list: proposable again by a next wave
            ControlPlanParcel.objects.filter(
                wave=wave, control_plan_parcel_status=ControlPlanParcelStatus.PROPOSED
            ).delete()

            wave.control_plan_wave_status = ControlPlanWaveStatus.VALIDATED
            wave.validated_by = user
            wave.validated_at = now
            wave.save()
            _invalidate_counts_on_commit()

        return {
            "planned_parcels_count": len(planned),
            # « À contrôler » now: the ones the plan switched and those already so
            "switched_objects_count": len(plan_objects),
            "skipped_parcels": [
                {
                    "id_parcellaire": row.id_parcellaire,
                    "commune_name": row.commune_name,
                }
                for row in skipped
            ],
        }


# ----------------------------------------------------------------------- plan parcels


class ControlPlanParcelService:
    @staticmethod
    def list_section(
        control_plan: ControlPlan,
        section: str,
        follow_up_status: Optional[str] = None,
    ) -> QuerySet[ControlPlanParcel]:
        queryset = (
            ControlPlanParcel.objects.filter(control_plan=control_plan)
            .select_related("wave", "commune", "parcel")
            .defer("commune__geometry", "parcel__geometry")
        )

        if section in (
            ControlPlanParcelSection.PROPOSED,
            ControlPlanParcelSection.WAITING,
        ):
            draft = control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ).first()
            if draft is None:
                return queryset.none()

            proposed, waiting = _split_proposals(draft, queryset)
            return (
                proposed if section == ControlPlanParcelSection.PROPOSED else waiting
            ).order_by("rank", "id")

        if section == ControlPlanParcelSection.PLANNED:
            queryset = queryset.filter(
                control_plan_parcel_status=ControlPlanParcelStatus.PLANNED
            ).annotate(**follow_up_annotations())
            if follow_up_status == ControlPlanFollowUpStatus.TO_CONTROL:
                queryset = queryset.filter(has_to_control=True)
            elif follow_up_status == ControlPlanFollowUpStatus.CONTROLLED:
                queryset = queryset.filter(has_to_control=False, has_controlled=True)
            elif follow_up_status == ControlPlanFollowUpStatus.RELEASED:
                queryset = queryset.filter(has_to_control=False, has_controlled=False)
            return queryset.order_by("wave__number", "rank", "id")

        # ranks restart with each wave and a bulk exclusion shares one timestamp
        return queryset.filter(control_plan_parcel_status=section).order_by(
            "-status_changed_at", "rank", "id"
        )

    @staticmethod
    def follow_up_status(plan_parcel: ControlPlanParcel) -> Optional[str]:
        if plan_parcel.control_plan_parcel_status != ControlPlanParcelStatus.PLANNED:
            return None
        if not hasattr(plan_parcel, "has_to_control"):
            plan_parcel = (
                ControlPlanParcel.objects.filter(pk=plan_parcel.pk)
                .annotate(**follow_up_annotations())
                .get()
            )
        if plan_parcel.has_to_control:
            return ControlPlanFollowUpStatus.TO_CONTROL
        if plan_parcel.has_controlled:
            return ControlPlanFollowUpStatus.CONTROLLED
        return ControlPlanFollowUpStatus.RELEASED

    @staticmethod
    def exclude(
        plan_parcel: ControlPlanParcel, user: User
    ) -> Tuple[ControlPlanParcel, Optional[ControlPlanParcel]]:
        """The parcel and, when it was one of the proposed parcels, the first of the
        waiting list that takes its place."""
        with transaction.atomic():
            if plan_parcel.wave_id is None:
                raise Conflict("Seule une parcelle proposée peut être écartée")
            wave = _lock_draft_wave(plan_parcel.wave_id)
            plan_parcel = ControlPlanParcel.objects.select_for_update().get(
                pk=plan_parcel.pk
            )
            if (
                plan_parcel.control_plan_parcel_status
                != ControlPlanParcelStatus.PROPOSED
            ):
                raise Conflict("Seule une parcelle proposée peut être écartée")

            proposed, waiting = _split_proposals(wave)
            replacement = (
                waiting.order_by("rank", "id").first()
                if not plan_parcel.added_by_agent
                and proposed.filter(pk=plan_parcel.pk).exists()
                else None
            )

            plan_parcel.control_plan_parcel_status = ControlPlanParcelStatus.EXCLUDED
            # restored, it goes back to its rank
            plan_parcel.added_by_agent = False
            plan_parcel.status_changed_by = user
            plan_parcel.status_changed_at = timezone.now()
            plan_parcel.save()

        return plan_parcel, replacement

    @staticmethod
    def live_objects(
        control_plan: ControlPlan,
        rows: List[ControlPlanParcel],
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> Dict[int, List[dict]]:
        """Per parcel of the draft, its objects to treat as they are now (an agent may have
        verified some since the proposal was computed), drawn as the map draws them."""
        draft = control_plan.waves.filter(
            control_plan_wave_status=ControlPlanWaveStatus.DRAFT
        ).first()
        parcel_ids = [row.parcel_id for row in rows if row.parcel_id]
        if draft is None or not parcel_ids:
            return {}

        user_group = control_plan.user_group
        criteria = resolve_criteria(
            draft.criteria,
            user,
            request_scoped_user_group,
            user_group,
            collectivity_commune_ids(user_group, control_plan.collectivity),
        )
        candidates = _collect_candidates(
            user,
            user_group,
            criteria,
            control_plan,
            parcel_ids=parcel_ids,
            ranked_draft_id=draft.id,
        )
        objects = {
            obj.detection_data_id: (parcel_id, obj)
            for parcel_id, candidate in candidates.items()
            for obj in candidate.objects.values()
        }

        live: Dict[int, List[dict]] = {}
        for detection in (
            Detection.objects.filter(detection_data_id__in=list(objects))
            .select_related("detection_object__object_type", "detection_data")
            .order_by("detection_object__object_type__name", "detection_object_id")
        ):
            parcel_id, obj = objects[detection.detection_data_id]
            live.setdefault(parcel_id, []).append(
                {
                    **_serialize_object(detection),
                    "validation_status": obj.validation_status,
                    "is_new": obj.is_new,
                }
            )
        return live

    @staticmethod
    def plan_objects(rows: List[ControlPlanParcel]) -> Dict[int, List[dict]]:
        """Per planned parcel (by row id), the objects the plan set « À contrôler », as
        they are now: the follow-up shows the treated ones too."""
        row_by_object = dict(
            ControlPlanParcelObject.objects.filter(
                control_plan_parcel__in=[row.id for row in rows]
            ).values_list("detection_object_id", "control_plan_parcel_id")
        )
        if not row_by_object:
            return {}

        objects: Dict[int, List[dict]] = {}
        for detection in (
            current_detections()
            .filter(detection_object_id__in=list(row_by_object))
            .select_related("detection_object__object_type", "detection_data")
            .annotate(is_new=is_new_object())
            .order_by("detection_object__object_type__name", "detection_object_id")
        ):
            objects.setdefault(row_by_object[detection.detection_object_id], []).append(
                {
                    **_serialize_object(detection),
                    "validation_status": detection.detection_data.detection_validation_status,
                    "is_new": detection.is_new,
                }
            )
        return objects

    @staticmethod
    def parcel_geometries(rows: List[ControlPlanParcel]) -> Dict[int, dict]:
        """Per parcel id, its cadastral outline as GeoJSON (the rows defer it)."""
        parcel_ids = [row.parcel_id for row in rows if row.parcel_id]
        if not parcel_ids:
            return {}
        return {
            parcel_id: json.loads(geometry.geojson)
            for parcel_id, geometry in Parcel.objects.filter(
                id__in=parcel_ids
            ).values_list("id", "geometry")
            if geometry is not None
        }

    @staticmethod
    def _lock_proposal_row(plan_parcel: ControlPlanParcel, message: str):
        if plan_parcel.wave_id is None:
            raise Conflict(message)
        wave = _lock_draft_wave(plan_parcel.wave_id)
        return wave, ControlPlanParcel.objects.select_for_update().get(
            pk=plan_parcel.pk
        )

    @staticmethod
    def include(plan_parcel: ControlPlanParcel) -> ControlPlanParcel:
        """Pulls a parcel of the waiting list into the proposal, on top of the count asked."""
        message = "Seule une parcelle de la liste d'attente peut être ajoutée au plan"
        with transaction.atomic():
            wave, plan_parcel = ControlPlanParcelService._lock_proposal_row(
                plan_parcel, message
            )
            _, waiting = _split_proposals(wave)
            if not waiting.filter(pk=plan_parcel.pk).exists():
                raise Conflict(message)

            plan_parcel.added_by_agent = True
            plan_parcel.save(update_fields=["added_by_agent", "updated_at"])

        return plan_parcel

    @staticmethod
    def put_back(plan_parcel: ControlPlanParcel) -> ControlPlanParcel:
        """Undoes `include`: the parcel goes back to its rank."""
        message = "Seule une parcelle ajoutée au plan peut être remise en attente"
        with transaction.atomic():
            _, plan_parcel = ControlPlanParcelService._lock_proposal_row(
                plan_parcel, message
            )
            if (
                plan_parcel.control_plan_parcel_status
                != ControlPlanParcelStatus.PROPOSED
                or not plan_parcel.added_by_agent
            ):
                raise Conflict(message)

            plan_parcel.added_by_agent = False
            plan_parcel.save(update_fields=["added_by_agent", "updated_at"])

        return plan_parcel

    @staticmethod
    def restore(plan_parcel: ControlPlanParcel, user: User) -> None:
        """An excluded parcel goes back to the draft at its rank; otherwise (excluded by an
        earlier wave, or removed) the plan forgets it, so a next wave may propose it."""
        with transaction.atomic():
            control_plan = _lock_active_plan(plan_parcel.control_plan_id)
            draft = control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ).first()

            plan_parcel = ControlPlanParcel.objects.select_for_update().get(
                pk=plan_parcel.pk
            )
            if plan_parcel.control_plan_parcel_status not in (
                ControlPlanParcelStatus.EXCLUDED,
                ControlPlanParcelStatus.REMOVED,
            ):
                raise Conflict(
                    "Seule une parcelle écartée ou retirée peut être réintégrée"
                )

            if (
                plan_parcel.control_plan_parcel_status
                == ControlPlanParcelStatus.EXCLUDED
                and draft is not None
                and plan_parcel.wave_id == draft.id
            ):
                plan_parcel.control_plan_parcel_status = (
                    ControlPlanParcelStatus.PROPOSED
                )
                plan_parcel.status_changed_by = user
                plan_parcel.status_changed_at = timezone.now()
                plan_parcel.save()
                return

            plan_parcel.delete()

    @staticmethod
    def remove(
        plan_parcel: ControlPlanParcel,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> ControlPlanParcel:
        """Undoes what the plan did on the parcel: its objects still « À contrôler » go back
        to the control status they had (« Non contrôlé » unless already « À contrôler »),
        and to « Non vérifié » when the plan had promoted them."""
        with transaction.atomic():
            # a closed plan leaves its statuses as they are
            _lock_active_plan(plan_parcel.control_plan_id)
            plan_parcel = ControlPlanParcel.objects.select_for_update().get(
                pk=plan_parcel.pk
            )
            if (
                plan_parcel.control_plan_parcel_status
                != ControlPlanParcelStatus.PLANNED
            ):
                raise Conflict("Seule une parcelle du plan peut en être retirée")

            plan_objects = {
                plan_object.detection_object_id: plan_object
                for plan_object in plan_parcel.control_plan_parcel_objects.all()
            }
            # the current detection: after a new imagery import it is a newer row that
            # inherited « À contrôler »
            detections = list(
                current_detections().filter(detection_object_id__in=plan_objects)
            )
            # locked before the other plans are read: a validation of another group
            # switching these objects now is either seen whole or waits
            detection_datas = {
                detection_data.id: detection_data
                for detection_data in DetectionData.objects.select_for_update()
                .filter(
                    id__in=[detection.detection_data_id for detection in detections]
                )
                .order_by("id")
            }
            # left alone when another active plan holds it now
            holders = list(
                ControlPlanParcelObject.objects.filter(
                    detection_object_id__in=plan_objects.keys(),
                    control_plan_parcel__control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
                    control_plan_parcel__control_plan__control_plan_status=ControlPlanStatus.ACTIVE,
                    control_plan_parcel__control_plan__deleted=False,
                ).exclude(control_plan_parcel=plan_parcel)
            )
            claimed_elsewhere = {holder.detection_object_id for holder in holders}
            # a plan that took the object once this one had switched it found it « À
            # contrôler »: it now restores what this plan would have
            handed_over = []
            for holder in holders:
                plan_object = plan_objects[holder.detection_object_id]
                if (
                    holder.previous_control_status == DetectionControlStatus.TO_CONTROL
                    and plan_object.previous_control_status
                    != DetectionControlStatus.TO_CONTROL
                ):
                    holder.previous_control_status = plan_object.previous_control_status
                    holder.previous_validation_status = (
                        plan_object.previous_validation_status
                    )
                    handed_over.append(holder)
            if handed_over:
                ControlPlanParcelObject.objects.bulk_update(
                    handed_over,
                    ["previous_control_status", "previous_validation_status"],
                )
            detections = [
                detection
                for detection in detections
                if detection.detection_object_id not in claimed_elsewhere
            ]

            now = timezone.now()
            detections_to_check = []
            detection_datas_to_update = []
            for detection in detections:
                detection_data = detection_datas.get(detection.detection_data_id)
                if (
                    detection_data is None
                    or detection_data.detection_control_status
                    != DetectionControlStatus.TO_CONTROL
                ):
                    continue

                plan_object = plan_objects[detection.detection_object_id]
                detection_data.set_detection_control_status(
                    plan_object.previous_control_status
                )
                if (
                    plan_object.previous_validation_status
                    == DetectionValidationStatus.DETECTED_NOT_VERIFIED
                    and detection_data.detection_validation_status
                    == DetectionValidationStatus.SUSPECT
                ):
                    detection_data.detection_validation_status = (
                        DetectionValidationStatus.DETECTED_NOT_VERIFIED
                    )
                if (
                    detection_data.detection_control_status
                    == DetectionControlStatus.TO_CONTROL
                    and detection_data.detection_validation_status
                    != DetectionValidationStatus.DETECTED_NOT_VERIFIED
                ):
                    # already « À contrôler » before the plan, and still as it left it
                    continue
                detection_data.user_last_update = user
                detection_data.updated_at = now
                detections_to_check.append(detection)
                detection_datas_to_update.append(detection_data)

            if detections_to_check:
                DetectionPermission(
                    user=user, scoped_user_group=request_scoped_user_group
                ).validate_detections_edit_permission(detections=detections_to_check)
                bulk_update_with_history(
                    detection_datas_to_update,
                    DetectionData,
                    DETECTION_DATA_SWITCHED_FIELDS,
                    batch_size=500,
                    default_user=user,
                    default_change_reason=CONTROL_PLAN_HISTORY_CHANGE_REASON,
                )

            plan_parcel.control_plan_parcel_status = ControlPlanParcelStatus.REMOVED
            plan_parcel.status_changed_by = user
            plan_parcel.status_changed_at = now
            plan_parcel.save()
            _invalidate_counts_on_commit()

        return plan_parcel

    @staticmethod
    def add(
        control_plan: ControlPlan,
        parcel: Parcel,
        user: User,
        request_scoped_user_group: Optional[UserGroup] = None,
    ) -> ControlPlanParcel:
        """An agent adds a parcel to the plan by hand, outside any wave: its objects to
        treat turn « À contrôler » at once, as a validation sets them. The plan forgets
        what it held of the parcel (a proposal of the draft, an exclusion, a removal)."""
        with transaction.atomic():
            control_plan = _lock_active_plan(control_plan.pk)
            if not control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.VALIDATED
            ).exists():
                raise Conflict(PLAN_IN_PREPARATION_MESSAGE)
            # as a validation: the group's plannings run one after the other
            user_group = UserGroup.objects.select_for_update(no_key=True).get(
                pk=control_plan.user_group_id
            )
            if parcel.commune_id not in collectivity_commune_ids(
                user_group, control_plan.collectivity
            ):
                raise ValidationError(
                    {
                        "parcel_uuid": [
                            "Cette parcelle n'est pas dans la collectivité du plan"
                        ]
                    }
                )

            existing = (
                ControlPlanParcel.objects.select_for_update()
                .filter(control_plan=control_plan, parcel=parcel)
                .first()
            )
            if (
                existing is not None
                and existing.control_plan_parcel_status
                == ControlPlanParcelStatus.PLANNED
            ):
                raise Conflict(ALREADY_PLANNED_MESSAGE)

            candidate, criteria = _manual_candidate(
                user, request_scoped_user_group, user_group, parcel.id
            )
            detection_datas = _lock_switchable(
                {parcel.id: candidate} if candidate else {},
                user,
                request_scoped_user_group,
            )
            if candidate is None or not candidate.objects:
                raise Conflict(NOTHING_TO_CONTROL_MESSAGE)

            if existing is not None:
                existing.delete()

            now = timezone.now()
            info = _parcel_infos([parcel.id])[parcel.id]
            last_rank = ControlPlanParcel.objects.filter(
                control_plan=control_plan,
                wave__isnull=True,
                control_plan_parcel_status__in=[
                    ControlPlanParcelStatus.PLANNED,
                    ControlPlanParcelStatus.REMOVED,
                ],
            ).aggregate(last_rank=Max("rank"))["last_rank"]
            row = ControlPlanParcel(
                control_plan=control_plan,
                # no wave: added by hand, after the waves in the plan's order
                wave=None,
                parcel=parcel,
                id_parcellaire=info.id_parcellaire,
                prefix=info.prefix,
                section=info.section,
                num_parcel=info.num_parcel,
                commune_id=info.commune_id,
                control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
                rank=(last_rank or 0) + 1,
                status_changed_by=user,
                status_changed_at=now,
            )
            _apply_candidate(
                row,
                candidate,
                _object_types_of([candidate]),
                _zone_group_names(criteria.zone_groups),
            )
            row.save()

            plan_objects, detection_datas_to_update = _switch_objects(
                row, candidate, detection_datas, user, now
            )
            _write_switched(detection_datas_to_update, user)
            ControlPlanParcelObject.objects.bulk_create(plan_objects)
            _invalidate_counts_on_commit()

        return row

    @staticmethod
    def preview(plan_parcel: ControlPlanParcel, user: User) -> dict:
        """The parcel and the objects its row lists, on the imagery, as the group sees them:
        each year shows the objects as detected on it, not today's outlines. The other
        objects of the parcel (another type, outside the zones…) are not drawn."""
        from core.permissions.tile_set import TileSetPermission
        from core.serializers.tile_set import TileSetMinimalSerializer

        empty = {
            "parcel_geometry": None,
            "bounds": None,
            "detection_objects": [],
            "tile_set_previews": [],
        }
        if plan_parcel.parcel_id is None:
            return empty

        user_group = plan_parcel.control_plan.user_group
        parcel_geometry = (
            Parcel.objects.filter(id=plan_parcel.parcel_id)
            .values_list("geometry", flat=True)
            .first()
        )
        if parcel_geometry is None:
            return empty

        current = [
            detection
            for detection in visible_current_detections(user, user_group)
            .filter(
                detection_object__parcel_id=plan_parcel.parcel_id,
                detection_object__uuid__in=(plan_parcel.summary or {}).get(
                    "detection_object_uuids", []
                ),
            )
            .select_related("detection_object__object_type", "detection_data")
            .order_by("id")
            if detection.detection_data is not None
        ]
        tile_set_previews = TileSetPermission(
            user=user, scoped_user_group=user_group
        ).get_previews(filter_tile_set_intersects_geometry=parcel_geometry)

        shown_tile_set_ids = [
            preview["tile_set"].id
            for preview in tile_set_previews
            if preview["preview"]
        ]
        detections_by_tile_set = defaultdict(list)
        for detection in (
            Detection.objects.filter(
                detection_object_id__in=[
                    detection.detection_object_id for detection in current
                ],
                tile_set_id__in=shown_tile_set_ids,
            )
            .select_related("detection_object__object_type")
            .order_by("id")
        ):
            detections_by_tile_set[detection.tile_set_id].append(detection)

        geometries = [parcel_geometry] + [
            detection.geometry
            for detections in detections_by_tile_set.values()
            for detection in detections
        ]

        def serialize_object(detection: Detection) -> dict:
            return {
                "uuid": str(detection.detection_object.uuid),
                "object_type_name": detection.detection_object.object_type.name,
                "object_type_color": detection.detection_object.object_type.color,
                "geometry": json.loads(detection.geometry.geojson),
            }

        return {
            "parcel_geometry": json.loads(parcel_geometry.geojson),
            "bounds": list(
                GeometryCollection(*geometries, srid=parcel_geometry.srid).extent
            ),
            "detection_objects": [
                {
                    **serialize_object(detection),
                    "detection_control_status": detection.detection_data.detection_control_status,
                    "detection_validation_status": detection.detection_data.detection_validation_status,
                }
                for detection in current
            ],
            "tile_set_previews": [
                {
                    "tile_set": TileSetMinimalSerializer(preview["tile_set"]).data,
                    "preview": preview["preview"],
                    "detection_objects": [
                        serialize_object(detection)
                        for detection in detections_by_tile_set[preview["tile_set"].id]
                    ],
                }
                for preview in tile_set_previews
            ],
        }


# ----------------------------------------------------------------------- plans


class CollectivityTaken(Conflict):
    """The group runs a plan on this collectivity already: its uuid leads to it."""

    def __init__(self, control_plan: ControlPlan):
        super().__init__(
            {
                "detail": f"Votre groupe a déjà un plan de contrôle en cours sur cette collectivité : « {control_plan.name} »",
                "control_plan_uuid": str(control_plan.uuid),
            }
        )


def _active_plan_on(
    user_group: UserGroup, collectivity: GeoZone, exclude_pk: Optional[int] = None
) -> Optional[ControlPlan]:
    plans = ControlPlan.objects.filter(
        user_group=user_group,
        collectivity=collectivity,
        control_plan_status=ControlPlanStatus.ACTIVE,
        deleted=False,
    )
    if exclude_pk is not None:
        plans = plans.exclude(pk=exclude_pk)
    return plans.first()


class ControlPlanService:
    @staticmethod
    def create(
        user_group: UserGroup,
        collectivity: GeoZone,
        user: User,
        name: Optional[str] = None,
    ) -> ControlPlan:
        # a wave needs at least one: the plan could never be computed
        if not group_zones(user_group).exists():
            raise ValidationError(
                {
                    "user_group_uuid": [
                        "Ce groupe n'a aucune zone à enjeux active : un plan de contrôle en a besoin"
                    ]
                }
            )

        with transaction.atomic():
            # two members creating at once: the second one waits, then finds the first plan
            UserGroup.objects.select_for_update(no_key=True).get(pk=user_group.pk)
            existing = _active_plan_on(user_group, collectivity)
            if existing is not None:
                raise CollectivityTaken(existing)

            return ControlPlan.objects.create(
                user_group=user_group,
                collectivity=collectivity,
                name=name or ControlPlanService._default_name(user_group, collectivity),
                created_by=user,
            )

    @staticmethod
    def change_collectivity(
        control_plan: ControlPlan, collectivity: GeoZone
    ) -> ControlPlan:
        """Until its first wave is validated, a plan may move to another collectivity: what
        it held of the previous one (the draft, its exclusions) goes."""
        with transaction.atomic():
            control_plan = _lock_active_plan(control_plan.pk)
            if control_plan.collectivity_id == collectivity.id:
                return control_plan
            if control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.VALIDATED
            ).exists():
                raise Conflict(
                    "Ce plan de contrôle est validé : sa collectivité ne change plus"
                )
            UserGroup.objects.select_for_update(no_key=True).get(
                pk=control_plan.user_group_id
            )
            existing = _active_plan_on(
                control_plan.user_group, collectivity, exclude_pk=control_plan.pk
            )
            if existing is not None:
                raise CollectivityTaken(existing)

            for draft in control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ):
                ControlPlanWaveService._drop_draft(draft)
            ControlPlanParcel.objects.filter(control_plan=control_plan).delete()

            control_plan.collectivity = collectivity
            control_plan.name = ControlPlanService._default_name(
                control_plan.user_group, collectivity, exclude_pk=control_plan.pk
            )
            control_plan.save()

        return control_plan

    @staticmethod
    def _default_name(
        user_group: UserGroup, collectivity: GeoZone, exclude_pk: Optional[int] = None
    ) -> str:
        """« Plan de contrôle Bédarieux 2026 », then « … (2) »: a group runs several, the
        closed plans of a same collectivity and year are told apart by their name alone
        where they are cited."""
        base = f"Plan de contrôle {collectivity.name} {timezone.localdate().year}"
        taken = ControlPlan.objects.filter(
            user_group=user_group, deleted=False, name__startswith=base
        )
        if exclude_pk is not None:
            taken = taken.exclude(pk=exclude_pk)
        taken = set(taken.values_list("name", flat=True))
        name, number = base, 1
        while name in taken:
            number += 1
            name = f"{base} ({number})"
        return name

    @staticmethod
    def close(control_plan: ControlPlan, user: User) -> ControlPlan:
        """Statuses are left as they are: what is still « À contrôler » shows among the
        other parcels to control of the group's next plan."""
        with transaction.atomic():
            control_plan = _lock_active_plan(control_plan.pk)
            for draft in control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ):
                ControlPlanWaveService._drop_draft(draft)

            control_plan.control_plan_status = ControlPlanStatus.CLOSED
            control_plan.closed_by = user
            control_plan.closed_at = timezone.now()
            control_plan.save()
            _invalidate_counts_on_commit()

        return control_plan

    @staticmethod
    def delete(control_plan: ControlPlan) -> None:
        with transaction.atomic():
            control_plan = ControlPlan.objects.select_for_update(of=("self",)).get(
                pk=control_plan.pk
            )
            if control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.VALIDATED
            ).exists():
                raise Conflict(
                    "Des parcelles de ce plan sont déjà à contrôler : clôturez-le plutôt que de le supprimer"
                )

            for draft in control_plan.waves.filter(
                control_plan_wave_status=ControlPlanWaveStatus.DRAFT
            ):
                ControlPlanWaveService._drop_draft(draft)

            control_plan.deleted = True
            control_plan.deleted_at = timezone.now()
            control_plan.save()
            _invalidate_counts_on_commit()

    @staticmethod
    def counters(control_plan: ControlPlan) -> dict:
        follow_ups = list(
            ControlPlanParcel.objects.filter(
                control_plan=control_plan,
                control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
            )
            .annotate(**follow_up_annotations())
            .values_list("has_to_control", "has_controlled")
        )
        to_control = sum(1 for has_to_control, _ in follow_ups if has_to_control)
        controlled = sum(
            1
            for has_to_control, has_controlled in follow_ups
            if not has_to_control and has_controlled
        )
        by_status = dict(
            ControlPlanParcel.objects.filter(control_plan=control_plan)
            .values("control_plan_parcel_status")
            .annotate(count=Count("id"))
            .values_list("control_plan_parcel_status", "count")
        )

        return {
            "planned": len(follow_ups),
            "to_control": to_control,
            "controlled": controlled,
            "released": len(follow_ups) - to_control - controlled,
            "removed": by_status.get(ControlPlanParcelStatus.REMOVED, 0),
            "excluded": by_status.get(ControlPlanParcelStatus.EXCLUDED, 0),
        }

    @staticmethod
    def active_plans_by_group(user_groups) -> Dict[int, List[dict]]:
        plans_by_group = defaultdict(list)
        for control_plan in (
            ControlPlan.objects.filter(
                user_group__in=user_groups,
                control_plan_status=ControlPlanStatus.ACTIVE,
                deleted=False,
            )
            .select_related("collectivity")
            .order_by("collectivity__name", "id")
        ):
            plans_by_group[control_plan.user_group_id].append(
                {
                    "uuid": control_plan.uuid,
                    "name": control_plan.name,
                    "collectivity": (
                        serialize_collectivity(control_plan.collectivity)
                        if control_plan.collectivity
                        else None
                    ),
                }
            )
        return plans_by_group

    @staticmethod
    def groups(permission: ControlPlanPermission) -> List[dict]:
        user_groups = list(permission.accessible_groups().order_by("name"))
        plans_by_group = ControlPlanService.active_plans_by_group(user_groups)

        return [
            {
                "uuid": user_group.uuid,
                "name": user_group.name,
                "user_group_type": user_group.user_group_type,
                "can_edit": permission.can_edit(user_group),
                "active_control_plans": plans_by_group.get(user_group.id, []),
            }
            for user_group in user_groups
        ]

    @staticmethod
    def collectivities(
        user_group: UserGroup, q: str = "", uuid: Optional[str] = None, limit: int = 20
    ) -> List[dict]:
        """The EPCIs and communes of the group's territory a plan may run on, matching `q`
        (name or code) or `uuid`, EPCIs first, each with the group's plan running on it."""
        commune_ids = territory_communes(user_group).values("id")
        communes = GeoCommune.objects.filter(id__in=commune_ids, deleted=False)
        epcis = GeoEpci.objects.filter(
            id__in=GeoCommune.objects.filter(id__in=commune_ids).values("epci_id"),
            deleted=False,
        )
        if uuid:
            communes = communes.filter(uuid=uuid)
            epcis = epcis.filter(uuid=uuid)
        q = (q or "").strip()
        if q:
            normalized = normalize(q)
            communes = communes.filter(
                Q(name_normalized__icontains=normalized) | Q(iso_code__startswith=q)
            )
            epcis = epcis.filter(
                Q(name_normalized__icontains=normalized) | Q(siren_code__startswith=q)
            )

        zones = [
            *epcis.order_by("name", "id").defer("geometry")[:limit],
            *communes.order_by("name", "id").defer("geometry")[:limit],
        ][:limit]
        active_plans = {
            collectivity_id: (uuid, name)
            for collectivity_id, uuid, name in ControlPlan.objects.filter(
                user_group=user_group,
                collectivity_id__in=[zone.id for zone in zones],
                control_plan_status=ControlPlanStatus.ACTIVE,
                deleted=False,
            ).values_list("collectivity_id", "uuid", "name")
        }

        return [
            {
                "uuid": zone.uuid,
                "name": zone.name,
                "code": (
                    zone.iso_code if isinstance(zone, GeoCommune) else zone.siren_code
                ),
                "geo_zone_type": (
                    GeoZoneType.COMMUNE
                    if isinstance(zone, GeoCommune)
                    else GeoZoneType.EPCI
                ),
                "active_control_plan": (
                    {"uuid": active_plans[zone.id][0], "name": active_plans[zone.id][1]}
                    if zone.id in active_plans
                    else None
                ),
            }
            for zone in zones
        ]

    @staticmethod
    def object_status(
        permission: ControlPlanPermission, detection_object: DetectionObject
    ) -> List[dict]:
        """Where an object stands in each active plan of the caller's groups covering its
        parcel's commune (by the commune or its EPCI). A group whose territory holds it
        but runs no plan there gets one entry without a plan."""
        # the parcel decides: a plan takes parcels of its collectivity
        commune_id = (
            detection_object.parcel.commune_id
            if detection_object.parcel
            else detection_object.commune_id
        )
        if not commune_id:
            return []
        commune = (
            GeoCommune.objects.filter(id=commune_id)
            .defer("geometry")
            .select_related(None)
            .first()
        )
        if commune is None:
            return []

        statuses = []
        for user_group in permission.accessible_groups().order_by("name", "id"):
            if not territory_communes(user_group).filter(id=commune_id).exists():
                continue

            can_edit = permission.can_edit(user_group)
            group = {
                "uuid": user_group.uuid,
                "name": user_group.name,
                "user_group_type": user_group.user_group_type,
            }
            control_plans = list(
                ControlPlan.objects.filter(
                    user_group=user_group,
                    control_plan_status=ControlPlanStatus.ACTIVE,
                    deleted=False,
                )
                .filter(
                    Q(collectivity_id=commune_id)
                    | Q(collectivity_id=commune.epci_id, collectivity__isnull=False)
                )
                .select_related("collectivity")
                .order_by("collectivity__name", "id")
            )
            for control_plan in control_plans or [None]:
                state, plannable_objects_count = ControlPlanService._object_state(
                    permission, user_group, control_plan, detection_object, can_edit
                )
                statuses.append(
                    {
                        "user_group": group,
                        "can_edit": can_edit,
                        "control_plan": (
                            {
                                "uuid": control_plan.uuid,
                                "name": control_plan.name,
                                "collectivity": (
                                    serialize_collectivity(control_plan.collectivity)
                                    if control_plan.collectivity
                                    else None
                                ),
                            }
                            if control_plan
                            else None
                        ),
                        # NO_PLAN: the commune a new plan would run on
                        "commune": {
                            "uuid": commune.uuid,
                            "name": commune.name,
                            "code": commune.iso_code,
                            "geo_zone_type": GeoZoneType.COMMUNE,
                        },
                        "state": state,
                        # what adding the parcel would set « À contrôler », when it can be
                        "plannable_objects_count": plannable_objects_count,
                    }
                )
        return statuses

    @staticmethod
    def _object_state(
        permission: ControlPlanPermission,
        user_group: UserGroup,
        control_plan: Optional[ControlPlan],
        detection_object: DetectionObject,
        can_edit: bool,
    ) -> Tuple[str, Optional[int]]:
        if control_plan is None:
            return ControlPlanObjectState.NO_PLAN, None

        planned = ControlPlanParcel.objects.filter(
            control_plan=control_plan,
            control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
        )
        if ControlPlanParcelObject.objects.filter(
            control_plan_parcel__in=planned, detection_object=detection_object
        ).exists():
            return ControlPlanObjectState.OBJECT_IN_PLAN, None
        if (
            detection_object.parcel_id
            and planned.filter(parcel_id=detection_object.parcel_id).exists()
        ):
            return ControlPlanObjectState.PARCEL_IN_PLAN, None
        if not control_plan.waves.filter(
            control_plan_wave_status=ControlPlanWaveStatus.VALIDATED
        ).exists():
            return ControlPlanObjectState.IN_PREPARATION, None
        if detection_object.parcel_id is None:
            return ControlPlanObjectState.NO_PARCEL, None

        candidate, _ = _manual_candidate(
            permission.user,
            permission.scoped_user_group,
            user_group,
            detection_object.parcel_id,
        )
        detection_data_ids = (
            [obj.detection_data_id for obj in candidate.objects.values()]
            if candidate
            else []
        )
        if detection_data_ids and can_edit:
            # what the addition will switch: the objects the agent may edit
            detection_data_ids = list(
                DetectionPermission(
                    user=permission.user,
                    scoped_user_group=permission.scoped_user_group,
                )
                .writable_detections(
                    Detection.objects.filter(detection_data_id__in=detection_data_ids)
                )
                .values_list("detection_data_id", flat=True)
                .distinct()
            )
        if not detection_data_ids:
            return ControlPlanObjectState.NOTHING_TO_CONTROL, None
        return ControlPlanObjectState.ADDABLE, len(detection_data_ids)

    @staticmethod
    def prerequisites(
        user: User,
        request_scoped_user_group: Optional[UserGroup],
        user_group: UserGroup,
    ) -> dict:
        """What the « nettoyage » left: objects still « Non vérifié » that a plan could take
        (on a cadastral parcel), with the defaults of the map filters."""
        detections = visible_current_detections(user, user_group).filter(
            detection_object__parcel__isnull=False,
            detection_object__object_type__in=[
                object_type
                for object_type, _ in plan_object_types(
                    user, request_scoped_user_group, user_group
                )
            ],
            detection_data__detection_control_status__in=PLANNABLE_CONTROL_STATUSES,
        )
        detections = score_at_least(detections, DEFAULT_SCORE_MIN)
        zone_ids = list(group_zones(user_group).values_list("id", flat=True))
        detections = in_zones(detections, zone_ids)
        detections = exclude_prescribed(detections)

        return {
            # a wave needs at least one: told before the criteria step
            "custom_zones_count": len(zone_ids),
            "unverified_objects_count": detections.filter(
                detection_data__detection_validation_status=DetectionValidationStatus.DETECTED_NOT_VERIFIED
            ).count(),
        }

    @staticmethod
    def criteria_options(
        user: User,
        request_scoped_user_group: Optional[UserGroup],
        user_group: UserGroup,
    ) -> dict:
        """The plan group's object types; its zones à enjeux grouped as the map layers
        are (one per category, an uncategorized zone alone), with the description of the
        category (of the zone when alone)."""
        object_types = [
            {
                "uuid": object_type.uuid,
                "name": object_type.name,
                "color": object_type.color,
                "status": object_type_status,
            }
            for object_type, object_type_status in plan_object_types(
                user, request_scoped_user_group, user_group
            )
        ]

        zone_groups = {}
        for zone in (
            group_zones(user_group)
            .select_related("geo_custom_zone_category")
            .order_by("name")
        ):
            category = zone.geo_custom_zone_category
            key = f"category-{category.uuid}" if category else f"zone-{zone.uuid}"
            zone_group = zone_groups.setdefault(
                key,
                {
                    "key": key,
                    "name": category.name if category else zone.name,
                    "color": category.color if category else zone.color,
                    "description": (
                        (category.description if category else zone.description) or ""
                    ).strip()
                    or None,
                    "custom_zone_uuids": [],
                },
            )
            zone_group["custom_zone_uuids"].append(zone.uuid)

        return {
            "object_types": object_types,
            "custom_zone_groups": sorted(
                zone_groups.values(), key=lambda zone_group: zone_group["name"].lower()
            ),
            "default_collectivity": ControlPlanService.default_collectivity(user_group),
            # the only commune of the territory: the plans have no collectivity to choose
            "single_collectivity": ControlPlanService.single_commune(user_group)
            is not None,
        }

    @staticmethod
    def single_commune(user_group: UserGroup) -> Optional[dict]:
        """The only commune of a group's territory: its plan has no perimeter to choose."""
        communes = list(
            territory_communes(user_group).values_list("uuid", "name", "iso_code")[:2]
        )
        if len(communes) != 1:
            return None
        uuid, name, code = communes[0]
        return {"uuid": uuid, "name": name, "code": code}

    @staticmethod
    def default_collectivity(user_group: UserGroup) -> Optional[dict]:
        """What a new plan of the group starts on: the only commune of its territory, or
        the only commune or EPCI a collectivity group is attached to. None for a DDTM or a
        group holding several."""
        single = ControlPlanService.single_commune(user_group)
        if single is None:
            if user_group.user_group_type == UserGroupType.DDTM:
                return None
            zones = list(
                GeoZone.objects.filter(user_groups=user_group, deleted=False).defer(
                    "geometry"
                )[:2]
            )
            if len(zones) != 1 or zones[0].geo_zone_type not in COLLECTIVITY_TYPES:
                return None
            uuid = zones[0].uuid
        else:
            uuid = single["uuid"]

        collectivity = GeoZone.objects.defer("geometry").get(uuid=uuid)
        active_plan = _active_plan_on(user_group, collectivity)
        return {
            **serialize_collectivity(collectivity),
            "active_control_plan": (
                {"uuid": active_plan.uuid, "name": active_plan.name}
                if active_plan
                else None
            ),
        }

    @staticmethod
    def out_of_plan_parcels(user: User, control_plan: ControlPlan) -> QuerySet[Parcel]:
        """« Autres parcelles à contrôler »: parcels of the territory holding an object
        « À contrôler » the plan did not set: by a closed plan of the group, by another
        group's plan, or without a plan (by hand, an import)."""
        from core.services.parcel_filter import ParcelFilterService

        user_group = control_plan.user_group
        zone_uuids = [
            str(uuid) for uuid in group_zones(user_group).values_list("uuid", flat=True)
        ]
        if not zone_uuids:
            return Parcel.objects.none()

        queryset = ParcelFilterService(
            user=user, scoped_user_group=user_group
        ).apply_filters(
            queryset=Parcel.objects.all(),
            filter_params={
                "customZonesUuids": ",".join(zone_uuids),
                # the objects drawn by an agent outside the zones are left out too
                "interfaceDrawn": "INSIDE_SELECTED_ZONES",
                "detectionControlStatuses": DetectionControlStatus.TO_CONTROL,
                "detectionValidationStatuses": ",".join(
                    [
                        DetectionValidationStatus.DETECTED_NOT_VERIFIED,
                        DetectionValidationStatus.SUSPECT,
                        DetectionValidationStatus.ILLEGAL,
                    ]
                ),
            },
            filter_has_detections=True,
            with_details=True,
        )
        planned_parcel_ids = ControlPlanParcel.objects.filter(
            control_plan=control_plan,
            control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
            parcel_id__isnull=False,
        ).values("parcel_id")

        return (
            queryset.exclude(id__in=planned_parcel_ids)
            .order_by("commune__name", "section", "num_parcel", "id")
            .distinct()
        )

    @staticmethod
    def out_of_plan_origins(
        control_plan: ControlPlan, object_ids_by_parcel: Dict[int, List[int]]
    ) -> Dict[int, List[dict]]:
        """Where the objects « À contrôler » of each parcel come from, one entry per
        origin: a closed plan of the group, another group's plan, or none."""
        object_ids = [
            object_id for ids in object_ids_by_parcel.values() for object_id in ids
        ]
        # the plan that set an object: the last to have planned it (rows are created at
        # validation) among those still holding it
        plan_by_object = {}
        for object_id, plan in (
            (
                plan_object.detection_object_id,
                plan_object.control_plan_parcel.control_plan,
            )
            for plan_object in ControlPlanParcelObject.objects.filter(
                detection_object_id__in=object_ids,
                control_plan_parcel__control_plan_parcel_status=ControlPlanParcelStatus.PLANNED,
                control_plan_parcel__control_plan__deleted=False,
            )
            .exclude(control_plan_parcel__control_plan=control_plan)
            .select_related("control_plan_parcel__control_plan")
            .order_by("id")
        ):
            plan_by_object[object_id] = plan

        origins = {}
        for parcel_id, ids in object_ids_by_parcel.items():
            found = {}
            for object_id in ids:
                plan = plan_by_object.get(object_id)
                if plan is None:
                    found.setdefault("NONE", {"type": "NONE"})
                elif plan.user_group_id != control_plan.user_group_id:
                    found.setdefault("OTHER_GROUP", {"type": "OTHER_GROUP_PLAN"})
                else:
                    # the group's only active plan is this one: the others are closed
                    found.setdefault(
                        plan.id,
                        {
                            "type": "CLOSED_PLAN",
                            "uuid": str(plan.uuid),
                            "name": plan.name,
                        },
                    )
            origins[parcel_id] = sorted(
                found.values(),
                key=lambda origin: OUT_OF_PLAN_ORIGINS_ORDER[origin["type"]],
            )
        return origins
