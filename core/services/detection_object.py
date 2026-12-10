from typing import Optional, List, Dict, Any
from django.db import transaction
from django.contrib.gis.geos import Point

from core.models.detection_object import DetectionObject
from core.models.detection_data import DetectionValidationStatus
from core.models.tile_set import TileSet, TileSetType
from core.models.user_group import UserGroup
from core.permissions.tile_set import TileSetPermission, TileSetPreview
from core.services.prescription import PrescriptionService
from core.permissions.detection import DetectionPermission
from core.permissions.user import UserPermission


class DetectionObjectService:
    @staticmethod
    def find_detections_by_coordinates(
        x: float,
        y: float,
        user,
        tile_set: Optional[TileSet] = None,
        tile_set_types: Optional[List[TileSetType]] = None,
    ) -> List[DetectionObject]:
        point = Point(x, y)

        detection_objects = DetectionObject.objects.filter(
            detections__geometry__intersects=point
        )

        if tile_set:
            detection_objects = detection_objects.filter(
                detections__tile_set__uuid=tile_set.uuid
            )

        if tile_set_types:
            detection_objects = detection_objects.filter(
                detections__tile_set__tile_set_type__in=tile_set_types
            )

        detection_objects = detection_objects.order_by("-detections__score").distinct()

        return list(detection_objects)

    @staticmethod
    def get_user_group_last_update(
        detection_object: DetectionObject,
    ) -> Optional[Dict[str, Any]]:
        from core.services.detection import DetectionService
        from core.serializers.user_group import UserGroupSerializer

        most_recent_detection = DetectionService.get_most_recent_detection(
            detection_object=detection_object
        )

        if not most_recent_detection:
            return None

        detection_data = most_recent_detection.detection_data
        if not detection_data.user_last_update:
            return None

        user_user_group = (
            detection_data.user_last_update.user_user_groups.order_by("created_at")
            .all()
            .first()
        )

        if not user_user_group:
            return None

        return UserGroupSerializer(user_user_group.user_group).data

    @staticmethod
    def get_filtered_detections_queryset(
        detection_object: DetectionObject,
        user,
        tile_set_previews: Optional[List[TileSetPreview]] = None,
        scoped_user_group: Optional[UserGroup] = None,
    ):
        if tile_set_previews is None:
            tile_set_previews = TileSetPermission(
                user=user, scoped_user_group=scoped_user_group
            ).get_previews(
                filter_tile_set_intersects_geometry=detection_object.detections.first().geometry,
            )

        return detection_object.detections.order_by("-tile_set__date").filter(
            tile_set__id__in=[preview["tile_set"].id for preview in tile_set_previews]
        )

    @staticmethod
    def get_tile_set_previews_data(
        detection_object: DetectionObject,
        user,
        scoped_user_group: Optional[UserGroup] = None,
    ):
        if not detection_object.detections.exists():
            return []

        # an object gone from the latest millésime opens on its last detection, wherever
        # that falls among the previews
        last_detection = max(
            detection_object.detections.all(),
            key=lambda detection: (detection.tile_set.date, detection.id),
        )

        return TileSetPermission(
            user=user, scoped_user_group=scoped_user_group
        ).get_previews(
            filter_tile_set_intersects_geometry=detection_object.detections.first().geometry,
            include_tile_set_id=last_detection.tile_set_id,
        )

    @staticmethod
    def get_user_group_rights(
        detection_object: DetectionObject,
        user,
        scoped_user_group: Optional[UserGroup] = None,
    ) -> List[str]:
        if not detection_object.detections.exists():
            return []

        detection_geometry = (
            detection_object.detections.order_by("-tile_set__date").first().geometry
        )
        point = detection_geometry.centroid
        user_permission = UserPermission(user, scoped_user_group=scoped_user_group)
        return user_permission.get_user_group_rights(points=[point])

    @staticmethod
    def get_custom_zones_reconciled(
        detection_object: DetectionObject,
    ) -> List[Dict[str, Any]]:
        from core.serializers.utils.custom_zones import (
            reconciliate_custom_zones_with_sub,
        )

        return reconciliate_custom_zones_with_sub(
            custom_zones=list(detection_object.geo_custom_zones.all()),
            sub_custom_zones=list(detection_object.geo_sub_custom_zones.all()),
        )

    @staticmethod
    def save_user_position(user, x: float, y: float) -> None:
        from core.services.user import UserService

        UserService.update_user_position(user=user, x=x, y=y)

    @staticmethod
    def get_detection_history_data(
        detection_object: DetectionObject,
        user,
        scoped_user_group: Optional[UserGroup] = None,
    ) -> List[Dict[str, Any]]:
        detections = detection_object.detections.order_by("-tile_set__date").all()

        if not detections:
            return []

        tile_sets = TileSetPermission(
            user=user, scoped_user_group=scoped_user_group
        ).list_(
            filter_tile_set_type_in=[TileSetType.PARTIAL, TileSetType.BACKGROUND],
            order_bys=["-date"],
            filter_tile_set_intersects_geometry=detections[0].geometry,
        )

        if not tile_sets:
            return []

        detection_history = []
        tile_set_id_detection_map = {
            detection.tile_set.id: detection for detection in detections
        }

        for tile_set in sorted(tile_sets, key=lambda t: t.date):
            detection = tile_set_id_detection_map.get(tile_set.id, None)

            detection_history.append({"tile_set": tile_set, "detection": detection})

        return detection_history

    @staticmethod
    def update_detection_object_comprehensive(
        detection_object: DetectionObject,
        user,
        address: Optional[str] = None,
        comment: Optional[str] = None,
        object_type_uuid: Optional[str] = None,
        scoped_user_group: Optional[UserGroup] = None,
    ) -> DetectionObject:
        from core.services.detection import DetectionService
        from core.models.object_type import ObjectType

        # Checked on the object, not on its most recent detection: an object whose tile
        # sets are all deactivated has none, and would then be edited with no check.
        DetectionPermission(
            user=user, scoped_user_group=scoped_user_group
        ).validate_detection_object_edit_permission(detection_object=detection_object)

        latest_detection = DetectionService.get_most_recent_detection(
            detection_object=detection_object
        )

        with transaction.atomic():
            if address is not None:
                detection_object.address = address
            if comment is not None:
                detection_object.comment = comment

            if (
                object_type_uuid
                and str(detection_object.object_type.uuid) != object_type_uuid
            ):
                object_type = ObjectType.objects.filter(uuid=object_type_uuid).first()
                if not object_type:
                    raise ValueError(
                        f"Object type with uuid {object_type_uuid} not found"
                    )

                detection_object.set_object_type(object_type)
                PrescriptionService.compute_prescription(
                    detection_object=detection_object
                )

                if (
                    latest_detection
                    and latest_detection.detection_data.detection_validation_status
                    == DetectionValidationStatus.DETECTED_NOT_VERIFIED
                ):
                    latest_detection.detection_data.detection_validation_status = (
                        DetectionValidationStatus.SUSPECT
                    )
                    latest_detection.detection_data.save()

            detection_object.save()
            return detection_object
