from typing import Optional
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response

from core.constants.control_plan import (
    ControlPlanFollowUpStatus,
    ControlPlanParcelSection,
)
from core.models.control_plan import (
    ControlPlan,
    ControlPlanParcel,
    ControlPlanStatus,
    ControlPlanWave,
)
from core.models.detection_object import DetectionObject
from core.models.parcel import Parcel
from core.permissions.control_plan import ControlPlanPermission
from core.serializers.control_plan import (
    ControlPlanAddParcelInputSerializer,
    ControlPlanCollectivityOptionSerializer,
    ControlPlanCreateSerializer,
    ControlPlanCriteriaSerializer,
    ControlPlanEligibleCountInputSerializer,
    ControlPlanGroupSerializer,
    ControlPlanOutOfPlanParcelSerializer,
    ControlPlanParcelSerializer,
    ControlPlanSerializer,
    ControlPlanUpdateSerializer,
    ControlPlanValidationResultSerializer,
    ControlPlanWaveInputSerializer,
    ControlPlanWaveSerializer,
    ControlPlanWaveUpdateSerializer,
    out_of_plan_detection_objects,
)
from core.services.control_plan import (
    ControlPlanParcelService,
    ControlPlanService,
    ControlPlanWaveService,
    resolve_collectivity,
)
from core.utils.permissions import ControlPlanFeaturePermission


def _parse_uuid(value) -> Optional[str]:
    if not value:
        return None
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValidationError({"collectivityUuid": "Identifiant invalide"})


class ControlPlanPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 200


class ControlPlanViewSetMixin(viewsets.GenericViewSet):
    """Plain GenericViewSet: the BaseViewSetMixin `/count/` route would skip the
    scoping of filter_queryset, and its default writes are not ours."""

    lookup_field = "uuid"
    permission_classes = [ControlPlanFeaturePermission]

    @property
    def control_plan_permission(self) -> ControlPlanPermission:
        if not hasattr(self, "_control_plan_permission"):
            self._control_plan_permission = ControlPlanPermission.from_request(
                self.request
            )
        return self._control_plan_permission

    @property
    def scoped_user_group(self):
        return self.control_plan_permission.scoped_user_group

    def get_serializer_context(self):
        return {
            "request": self.request,
            "control_plan_permission": self.control_plan_permission,
        }

    def _get_plan(self, plan_uuid) -> ControlPlan:
        try:
            control_plan = (
                self.control_plan_permission.plans()
                .select_related("user_group")
                .filter(uuid=plan_uuid)
                .first()
            )
        except DjangoValidationError:
            # a malformed uuid
            control_plan = None
        if control_plan is None:
            raise Http404("Plan de contrôle introuvable")
        return control_plan


class ControlPlanViewSet(ControlPlanViewSetMixin):
    serializer_class = ControlPlanSerializer
    pagination_class = None

    def get_queryset(self):
        return (
            self.control_plan_permission.plans()
            .select_related("user_group", "collectivity")
            .order_by("-created_at", "-id")
        )

    def _get_group_param(self, request):
        user_group_uuid = request.query_params.get("userGroupUuid")
        if not user_group_uuid:
            raise ValidationError({"userGroupUuid": "Ce paramètre est requis"})
        return self.control_plan_permission.get_group(user_group_uuid)

    def list(self, request):
        queryset = self.get_queryset()

        user_group_uuid = request.query_params.get("userGroupUuid")
        if user_group_uuid:
            queryset = queryset.filter(
                user_group=self.control_plan_permission.get_group(user_group_uuid)
            )

        plan_status = request.query_params.get("controlPlanStatus")
        if plan_status:
            if plan_status not in ControlPlanStatus.values:
                raise ValidationError({"controlPlanStatus": "Statut inconnu"})
            queryset = queryset.filter(control_plan_status=plan_status)

        return Response(self.get_serializer(queryset, many=True).data)

    def retrieve(self, request, uuid=None):
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request):
        serializer = ControlPlanCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user_group = self.control_plan_permission.get_group(data["user_group_uuid"])
        self.control_plan_permission.validate_edit(user_group)
        control_plan = ControlPlanService.create(
            user_group=user_group,
            collectivity=resolve_collectivity(user_group, data["collectivity_uuid"]),
            name=data.get("name"),
            user=request.user,
        )

        return Response(
            self.get_serializer(control_plan).data, status=status.HTTP_201_CREATED
        )

    def partial_update(self, request, uuid=None):
        control_plan = self.get_object()
        self.control_plan_permission.validate_edit(control_plan.user_group)

        serializer = ControlPlanUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        control_plan = ControlPlanService.change_collectivity(
            control_plan,
            resolve_collectivity(
                control_plan.user_group, serializer.validated_data["collectivity_uuid"]
            ),
        )
        return Response(self.get_serializer(control_plan).data)

    def destroy(self, request, uuid=None):
        control_plan = self.get_object()
        self.control_plan_permission.validate_edit(control_plan.user_group)
        ControlPlanService.delete(control_plan)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=True)
    def close(self, request, uuid=None):
        control_plan = self.get_object()
        self.control_plan_permission.validate_edit(control_plan.user_group)
        control_plan = ControlPlanService.close(control_plan, user=request.user)
        return Response(self.get_serializer(control_plan).data)

    @action(methods=["post"], detail=False, url_path="eligible-count")
    def eligible_count(self, request):
        serializer = ControlPlanEligibleCountInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user_group = self.control_plan_permission.get_group(data["user_group_uuid"])
        self.control_plan_permission.validate_edit(user_group)
        control_plan = None
        if data.get("control_plan_uuid"):
            control_plan = self._get_plan(data["control_plan_uuid"])
            if control_plan.user_group_id != user_group.id:
                raise ValidationError(
                    {"controlPlanUuid": "Ce plan n'est pas celui de ce groupe"}
                )

        return Response(
            ControlPlanWaveService.eligible_count(
                user_group=user_group,
                collectivity=resolve_collectivity(
                    user_group, data["collectivity_uuid"]
                ),
                control_plan=control_plan,
                criteria=ControlPlanCriteriaSerializer.to_storage(data["criteria"]),
                user=request.user,
                request_scoped_user_group=self.scoped_user_group,
            )
        )

    @action(methods=["get"], detail=False)
    def collectivities(self, request):
        """The communes and EPCIs a plan of the group may run on, each with the group's
        plan running on it."""
        user_group = self._get_group_param(request)
        return Response(
            ControlPlanCollectivityOptionSerializer(
                ControlPlanService.collectivities(
                    user_group,
                    q=request.query_params.get("q", ""),
                    uuid=_parse_uuid(request.query_params.get("collectivityUuid")),
                ),
                many=True,
            ).data
        )

    @action(methods=["get"], detail=False)
    def groups(self, request):
        return Response(
            ControlPlanGroupSerializer(
                ControlPlanService.groups(self.control_plan_permission), many=True
            ).data
        )

    @action(methods=["get"], detail=False, url_path="object-status")
    def object_status(self, request):
        """The sheet of an object on the map: whether it, or its parcel, is in the plan."""
        detection_object_uuid = request.query_params.get("detectionObjectUuid")
        if not detection_object_uuid:
            raise ValidationError({"detectionObjectUuid": "Ce paramètre est requis"})

        try:
            detection_object = (
                DetectionObject.objects.filter(
                    uuid=detection_object_uuid, deleted=False
                )
                .select_related("parcel")
                .defer("parcel__geometry")
                .first()
            )
        except DjangoValidationError:
            # a malformed uuid
            detection_object = None
        if detection_object is None:
            raise Http404("Objet introuvable")

        return Response(
            ControlPlanService.object_status(
                self.control_plan_permission, detection_object
            )
        )

    @action(methods=["post"], detail=True, url_path="add-parcel")
    def add_parcel(self, request, uuid=None):
        control_plan = self.get_object()
        self.control_plan_permission.validate_edit(control_plan.user_group)

        serializer = ControlPlanAddParcelInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parcel = (
            Parcel.objects.filter(
                uuid=serializer.validated_data["parcel_uuid"], deleted=False
            )
            .defer("geometry")
            .first()
        )
        if parcel is None:
            raise Http404("Parcelle introuvable")

        row = ControlPlanParcelService.add(
            control_plan,
            parcel,
            user=request.user,
            request_scoped_user_group=self.scoped_user_group,
        )
        row = (
            ControlPlanParcel.objects.select_related("wave", "commune", "parcel")
            .defer("commune__geometry", "parcel__geometry")
            .get(pk=row.pk)
        )
        return Response(
            ControlPlanParcelSerializer(
                row, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @action(methods=["get"], detail=False)
    def prerequisites(self, request):
        user_group = self._get_group_param(request)
        return Response(
            ControlPlanService.prerequisites(
                user=request.user,
                request_scoped_user_group=self.scoped_user_group,
                user_group=user_group,
            )
        )

    @action(methods=["get"], detail=False, url_path="criteria-options")
    def criteria_options(self, request):
        return Response(
            ControlPlanService.criteria_options(
                user=request.user,
                request_scoped_user_group=self.scoped_user_group,
                user_group=self._get_group_param(request),
            )
        )

    @action(methods=["get"], detail=True, url_path="out-of-plan")
    def out_of_plan(self, request, uuid=None):
        control_plan = self.get_object()
        queryset = ControlPlanService.out_of_plan_parcels(
            user=request.user, control_plan=control_plan
        )

        paginator = ControlPlanPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        origins = ControlPlanService.out_of_plan_origins(
            control_plan,
            {
                parcel.id: [
                    detection_object.id
                    for detection_object in out_of_plan_detection_objects(parcel)
                ]
                for parcel in page
            },
        )
        return paginator.get_paginated_response(
            ControlPlanOutOfPlanParcelSerializer(
                page,
                many=True,
                context={**self.get_serializer_context(), "origins": origins},
            ).data
        )


class ControlPlanWaveViewSet(ControlPlanViewSetMixin):
    serializer_class = ControlPlanWaveSerializer
    pagination_class = None

    def get_queryset(self):
        return ControlPlanWave.objects.filter(
            control_plan__in=self.control_plan_permission.plans()
        ).select_related("control_plan__user_group")

    def retrieve(self, request, uuid=None):
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request):
        serializer = ControlPlanWaveInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        control_plan = self._get_plan(data["control_plan_uuid"])
        self.control_plan_permission.validate_edit(control_plan.user_group)
        wave = ControlPlanWaveService.create(
            control_plan=control_plan,
            criteria=ControlPlanCriteriaSerializer.to_storage(data["criteria"]),
            parcels_count=data["parcels_count"],
            user=request.user,
            request_scoped_user_group=self.scoped_user_group,
        )

        return Response(self.get_serializer(wave).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, uuid=None):
        wave = self.get_object()
        self.control_plan_permission.validate_edit(wave.control_plan.user_group)

        # criteria are replaced whole: a partial nested serializer would skip their defaults
        serializer = ControlPlanWaveUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        wave = ControlPlanWaveService.update(
            wave,
            user=request.user,
            request_scoped_user_group=self.scoped_user_group,
            criteria=(
                ControlPlanCriteriaSerializer.to_storage(data["criteria"])
                if "criteria" in data
                else None
            ),
            parcels_count=data.get("parcels_count"),
        )

        return Response(self.get_serializer(wave).data)

    def destroy(self, request, uuid=None):
        wave = self.get_object()
        self.control_plan_permission.validate_edit(wave.control_plan.user_group)
        ControlPlanWaveService.delete_draft(wave)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=True)
    def validate(self, request, uuid=None):
        wave = self.get_object()
        self.control_plan_permission.validate_edit(wave.control_plan.user_group)
        result = ControlPlanWaveService.validate(
            wave, user=request.user, request_scoped_user_group=self.scoped_user_group
        )
        return Response(ControlPlanValidationResultSerializer(result).data)


class ControlPlanParcelViewSet(ControlPlanViewSetMixin):
    serializer_class = ControlPlanParcelSerializer
    pagination_class = ControlPlanPagination

    def get_queryset(self):
        return (
            ControlPlanParcel.objects.filter(
                control_plan__in=self.control_plan_permission.plans()
            )
            .select_related("control_plan__user_group", "wave", "commune", "parcel")
            .defer("commune__geometry", "parcel__geometry")
        )

    def list(self, request):
        plan_uuid = request.query_params.get("controlPlanUuid")
        if not plan_uuid:
            raise ValidationError({"controlPlanUuid": "Ce paramètre est requis"})
        control_plan = self._get_plan(plan_uuid)

        section = request.query_params.get("section", ControlPlanParcelSection.PLANNED)
        if section not in ControlPlanParcelSection.values:
            raise ValidationError({"section": "Section inconnue"})
        follow_up_status = request.query_params.get("followUpStatus")
        if (
            follow_up_status
            and follow_up_status not in ControlPlanFollowUpStatus.values
        ):
            raise ValidationError({"followUpStatus": "État de suivi inconnu"})

        queryset = ControlPlanParcelService.list_section(
            control_plan, section, follow_up_status=follow_up_status
        )
        page = self.paginate_queryset(queryset)
        context = self.get_serializer_context()
        if section in (
            ControlPlanParcelSection.PROPOSED,
            ControlPlanParcelSection.WAITING,
        ):
            context["live_objects"] = ControlPlanParcelService.live_objects(
                control_plan,
                page,
                user=request.user,
                request_scoped_user_group=self.scoped_user_group,
            )
        elif section == ControlPlanParcelSection.PLANNED:
            context["plan_objects"] = ControlPlanParcelService.plan_objects(page)
            context["parcel_geometries"] = ControlPlanParcelService.parcel_geometries(
                page
            )
        return self.get_paginated_response(
            ControlPlanParcelSerializer(page, many=True, context=context).data
        )

    def _get_editable_parcel(self) -> ControlPlanParcel:
        plan_parcel = self.get_object()
        self.control_plan_permission.validate_edit(plan_parcel.control_plan.user_group)
        return plan_parcel

    @action(methods=["post"], detail=True)
    def exclude(self, request, uuid=None):
        plan_parcel, replacement = ControlPlanParcelService.exclude(
            self._get_editable_parcel(), user=request.user
        )
        return Response(
            {
                **self.get_serializer(plan_parcel).data,
                # the waiting parcel that took its place, for the agent to be told
                "replacement": (
                    self.get_serializer(replacement).data if replacement else None
                ),
            }
        )

    @action(methods=["post"], detail=True)
    def include(self, request, uuid=None):
        plan_parcel = ControlPlanParcelService.include(self._get_editable_parcel())
        return Response(self.get_serializer(plan_parcel).data)

    @action(methods=["post"], detail=True, url_path="put-back")
    def put_back(self, request, uuid=None):
        plan_parcel = ControlPlanParcelService.put_back(self._get_editable_parcel())
        return Response(self.get_serializer(plan_parcel).data)

    @action(methods=["post"], detail=True)
    def restore(self, request, uuid=None):
        ControlPlanParcelService.restore(self._get_editable_parcel(), user=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=True)
    def remove(self, request, uuid=None):
        plan_parcel = ControlPlanParcelService.remove(
            self._get_editable_parcel(),
            user=request.user,
            request_scoped_user_group=self.scoped_user_group,
        )
        return Response(self.get_serializer(plan_parcel).data)

    @action(methods=["get"], detail=True)
    def preview(self, request, uuid=None):
        return Response(
            ControlPlanParcelService.preview(self.get_object(), user=request.user)
        )
