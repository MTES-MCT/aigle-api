from rest_framework import serializers

from core.constants.control_plan import (
    DEFAULT_PARCEL_CRITERION,
    DEFAULT_SORT,
    MAX_PARCELS_COUNT,
    ControlPlanParcelCriterion,
    ControlPlanSort,
)
from core.models.control_plan import (
    ControlPlan,
    ControlPlanParcel,
    ControlPlanParcelStatus,
    ControlPlanStatus,
    ControlPlanWave,
    ControlPlanWaveStatus,
)
from core.serializers import UuidTimestampedModelSerializerMixin
from core.serializers.parcel import ParcelListItemSerializer


def _unique(value, message):
    if len(set(value)) != len(value):
        raise serializers.ValidationError(message)
    return value


class ControlPlanCriteriaSerializer(serializers.Serializer):
    """What an agent picks for a wave. The perimeter is the plan's collectivity, the
    statuses, score and prescription of the objects are fixed (core.constants)."""

    object_types_uuids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1
    )
    custom_zone_groups = serializers.ListField(
        child=serializers.ListField(child=serializers.UUIDField(), min_length=1),
        min_length=1,
    )
    # « Parcelles avec procédure en cours »
    official_report_parcels = serializers.ChoiceField(
        choices=ControlPlanParcelCriterion.choices, default=DEFAULT_PARCEL_CRITERION
    )
    # « Autorisation d'urbanisme »
    authorized_parcels = serializers.ChoiceField(
        choices=ControlPlanParcelCriterion.choices, default=DEFAULT_PARCEL_CRITERION
    )
    # the order of the proposal, which picks its first parcels
    sort = serializers.ChoiceField(
        choices=ControlPlanSort.choices, default=DEFAULT_SORT
    )

    def validate_custom_zone_groups(self, value):
        _unique(
            [uuid for group in value for uuid in group],
            "Une zone à enjeux est choisie deux fois",
        )
        return value

    @staticmethod
    def to_storage(validated_data: dict) -> dict:
        """JSON-ready (uuids as strings), snake_case like the rest of the stored data."""
        return {
            **validated_data,
            "object_types_uuids": [
                str(uuid) for uuid in validated_data["object_types_uuids"]
            ],
            "custom_zone_groups": [
                [str(uuid) for uuid in group]
                for group in validated_data["custom_zone_groups"]
            ],
        }


class ControlPlanWaveInputSerializer(serializers.Serializer):
    control_plan_uuid = serializers.UUIDField()
    parcels_count = serializers.IntegerField(min_value=1, max_value=MAX_PARCELS_COUNT)
    criteria = ControlPlanCriteriaSerializer()


class ControlPlanEligibleCountInputSerializer(serializers.Serializer):
    user_group_uuid = serializers.UUIDField()
    collectivity_uuid = serializers.UUIDField()
    # the plan being prepared, whose parcels already taken are left out; none for a new one
    control_plan_uuid = serializers.UUIDField(required=False, allow_null=True)
    criteria = ControlPlanCriteriaSerializer()


class ControlPlanWaveUpdateSerializer(serializers.Serializer):
    parcels_count = serializers.IntegerField(
        min_value=1, max_value=MAX_PARCELS_COUNT, required=False
    )
    criteria = ControlPlanCriteriaSerializer(required=False)


class ControlPlanWaveSerializer(UuidTimestampedModelSerializerMixin):
    class Meta(UuidTimestampedModelSerializerMixin.Meta):
        model = ControlPlanWave
        fields = UuidTimestampedModelSerializerMixin.Meta.fields + [
            "control_plan_uuid",
            "number",
            "control_plan_wave_status",
            "criteria",
            "parcels_count",
            "eligible_parcels_count",
            "computed_at",
            "validated_at",
            "proposal",
        ]

    control_plan_uuid = serializers.UUIDField(
        source="control_plan.uuid", read_only=True
    )
    proposal = serializers.SerializerMethodField()

    def get_proposal(self, obj: ControlPlanWave):
        from core.services.control_plan import ControlPlanWaveService

        return ControlPlanWaveService.proposal_summary(obj)


class ControlPlanValidationResultSerializer(serializers.Serializer):
    planned_parcels_count = serializers.IntegerField()
    switched_objects_count = serializers.IntegerField()
    skipped_parcels = serializers.ListField(child=serializers.DictField())


class ControlPlanAddParcelInputSerializer(serializers.Serializer):
    parcel_uuid = serializers.UUIDField()


class ControlPlanCreateSerializer(serializers.Serializer):
    user_group_uuid = serializers.UUIDField()
    # a commune or an EPCI of the group's territory
    collectivity_uuid = serializers.UUIDField()
    # « Plan de contrôle <collectivity> <year> » when left out
    name = serializers.CharField(max_length=255, required=False)


class ControlPlanUpdateSerializer(serializers.Serializer):
    # until a wave is validated
    collectivity_uuid = serializers.UUIDField()


class ControlPlanSerializer(UuidTimestampedModelSerializerMixin):
    class Meta(UuidTimestampedModelSerializerMixin.Meta):
        model = ControlPlan
        fields = UuidTimestampedModelSerializerMixin.Meta.fields + [
            "name",
            "control_plan_status",
            "user_group",
            "collectivity",
            "closed_at",
            "can_edit",
            "validated_waves_count",
            "draft_wave",
            "last_validated_wave",
            "counters",
        ]

    user_group = serializers.SerializerMethodField()
    collectivity = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    validated_waves_count = serializers.SerializerMethodField()
    draft_wave = serializers.SerializerMethodField()
    # its criteria prefill the next wave
    last_validated_wave = serializers.SerializerMethodField()
    counters = serializers.SerializerMethodField()

    def get_user_group(self, obj: ControlPlan):
        return {"uuid": obj.user_group.uuid, "name": obj.user_group.name}

    def get_collectivity(self, obj: ControlPlan):
        from core.services.control_plan import serialize_collectivity

        if obj.collectivity is None:
            return None
        return serialize_collectivity(obj.collectivity)

    def get_can_edit(self, obj: ControlPlan):
        permission = self.context["control_plan_permission"]
        return (
            obj.control_plan_status == ControlPlanStatus.ACTIVE
            and permission.can_edit(obj.user_group)
        )

    def get_validated_waves_count(self, obj: ControlPlan):
        return obj.waves.filter(
            control_plan_wave_status=ControlPlanWaveStatus.VALIDATED
        ).count()

    def get_draft_wave(self, obj: ControlPlan):
        draft = obj.waves.filter(
            control_plan_wave_status=ControlPlanWaveStatus.DRAFT
        ).first()
        if draft is None:
            return None
        return ControlPlanWaveSerializer(draft, context=self.context).data

    def get_last_validated_wave(self, obj: ControlPlan):
        wave = (
            obj.waves.filter(control_plan_wave_status=ControlPlanWaveStatus.VALIDATED)
            .order_by("-number")
            .first()
        )
        if wave is None:
            return None
        return ControlPlanWaveSerializer(wave, context=self.context).data

    def get_counters(self, obj: ControlPlan):
        from core.services.control_plan import ControlPlanService

        return ControlPlanService.counters(obj)


class ControlPlanParcelSerializer(serializers.ModelSerializer):
    class Meta:
        model = ControlPlanParcel
        fields = [
            "uuid",
            "control_plan_parcel_status",
            "rank",
            "wave_number",
            "parcel_uuid",
            "id_parcellaire",
            "prefix",
            "section",
            "num_parcel",
            "commune",
            "contenance",
            "objects_count",
            "new_objects_count",
            "unverified_objects_count",
            "added_by_agent",
            "zone_names",
            "object_types",
            "detection_object_uuids",
            "prescription_date",
            "follow_up_status",
            "status_changed_at",
            "from_waiting_list",
            "objects",
            "geometry",
        ]

    wave_number = serializers.IntegerField(source="wave.number", default=None)
    parcel_uuid = serializers.UUIDField(source="parcel.uuid", default=None)
    contenance = serializers.IntegerField(source="parcel.contenance", default=None)
    commune = serializers.SerializerMethodField()
    zone_names = serializers.SerializerMethodField()
    object_types = serializers.SerializerMethodField()
    detection_object_uuids = serializers.SerializerMethodField()
    # the nearest estimated prescription, set by the « Bientôt prescrites » sort
    prescription_date = serializers.SerializerMethodField()
    follow_up_status = serializers.SerializerMethodField()
    # proposed because a parcel ranked before it was excluded
    from_waiting_list = serializers.SerializerMethodField()
    # its objects as they are now, on the draft's sections (those to treat) and the
    # planned one (those the plan set « À contrôler »), else empty: [{uuid, detection_uuid,
    # object_type: {uuid, name, color}, validation_status, control_status, is_new, geometry}]
    objects = serializers.SerializerMethodField()
    # the cadastral outline, on the planned section only (the follow-up map draws it)
    geometry = serializers.SerializerMethodField()

    def get_commune(self, obj: ControlPlanParcel):
        if obj.commune is None:
            return None
        return {
            "uuid": obj.commune.uuid,
            "name": obj.commune.name,
            "code": obj.commune.iso_code,
        }

    def get_zone_names(self, obj: ControlPlanParcel):
        return obj.summary.get("zone_names", [])

    def get_object_types(self, obj: ControlPlanParcel):
        return obj.summary.get("object_types", [])

    def get_detection_object_uuids(self, obj: ControlPlanParcel):
        return obj.summary.get("detection_object_uuids", [])

    def get_prescription_date(self, obj: ControlPlanParcel):
        return obj.summary.get("prescription_date")

    def get_follow_up_status(self, obj: ControlPlanParcel):
        from core.services.control_plan import ControlPlanParcelService

        return ControlPlanParcelService.follow_up_status(obj)

    def get_from_waiting_list(self, obj: ControlPlanParcel):
        return (
            obj.control_plan_parcel_status == ControlPlanParcelStatus.PROPOSED
            and not obj.added_by_agent
            and obj.wave is not None
            and obj.rank > obj.wave.parcels_count
        )

    def get_objects(self, obj: ControlPlanParcel):
        if "plan_objects" in self.context:
            return self.context["plan_objects"].get(obj.id, [])
        return self.context.get("live_objects", {}).get(obj.parcel_id, [])

    def get_geometry(self, obj: ControlPlanParcel):
        return self.context.get("parcel_geometries", {}).get(obj.parcel_id)


def out_of_plan_detection_objects(parcel):
    # the filtered prefetch: .all() would query again without the filters
    return getattr(parcel, "_prefetched_objects_cache", {}).get("detection_objects", [])


class ControlPlanOutOfPlanParcelSerializer(ParcelListItemSerializer):
    class Meta(ParcelListItemSerializer.Meta):
        fields = ParcelListItemSerializer.Meta.fields + [
            "detection_object_uuids",
            "origins",
        ]

    detection_object_uuids = serializers.SerializerMethodField()
    # [{type: PLAN | CLOSED_PLAN | OTHER_GROUP_PLAN | NONE, uuid?, name?}]
    origins = serializers.SerializerMethodField()

    def get_detection_object_uuids(self, obj):
        return [
            str(detection_object.uuid)
            for detection_object in out_of_plan_detection_objects(obj)
        ]

    def get_origins(self, obj):
        return self.context.get("origins", {}).get(obj.id, [])


class ControlPlanCollectivitySerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    code = serializers.CharField()
    geo_zone_type = serializers.CharField()


class ControlPlanActivePlanSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    collectivity = ControlPlanCollectivitySerializer(allow_null=True)


class ControlPlanGroupSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    user_group_type = serializers.CharField()
    can_edit = serializers.BooleanField()
    # one per collectivity, by name
    active_control_plans = ControlPlanActivePlanSerializer(many=True)


class ControlPlanReferenceSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()


class ControlPlanCollectivityOptionSerializer(ControlPlanCollectivitySerializer):
    # the group's plan running on it: a second one cannot be created
    active_control_plan = ControlPlanReferenceSerializer(allow_null=True)
