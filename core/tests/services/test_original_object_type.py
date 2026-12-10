"""`DetectionObject.original_object_type`: the type an object had before a user changed
it, NULL while it is the current one. The import reads it to link the detections of the
next millésimes."""

from importlib import import_module

from django.db import connection

from core.models.detection_object import DetectionObject
from core.services.detection import DetectionService
from core.services.detection_bulk_update import DetectionBulkUpdateService
from core.services.detection_object import DetectionObjectService
from core.tests.base import BaseTestCase
from core.tests.fixtures.detection_data import (
    create_detection,
    create_detection_data,
    create_detection_object,
    create_object_type,
)
from core.tests.fixtures.users import create_super_admin

BACKFILL_SQL = import_module(
    "core.migrations.0152_backfill_original_object_type"
).BACKFILL_SQL


class OriginalObjectTypeTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.user = create_super_admin(email="retype@test.com")
        self.predicted_type = create_object_type(name="Mobil-home")
        self.user_type = create_object_type(name="Greenhouse")
        self.other_type = create_object_type(name="Caravan")
        self.detection_object = create_detection_object(object_type=self.predicted_type)
        self.detection = create_detection(
            detection_object=self.detection_object,
            detection_data=create_detection_data(),
        )

    def _retype(self, object_type):
        DetectionObjectService.update_detection_object_comprehensive(
            detection_object=self.detection_object,
            user=self.user,
            object_type_uuid=str(object_type.uuid),
        )
        self.detection_object.refresh_from_db()

    def test_is_empty_until_the_type_changes(self):
        self._retype(self.predicted_type)

        self.assertIsNone(self.detection_object.original_object_type)

    def test_keeps_the_first_type_across_changes(self):
        self._retype(self.user_type)
        self._retype(self.other_type)

        self.assertEqual(self.detection_object.object_type, self.other_type)
        self.assertEqual(
            self.detection_object.original_object_type, self.predicted_type
        )

    def test_is_emptied_when_the_type_comes_back(self):
        self._retype(self.user_type)
        self._retype(self.predicted_type)

        self.assertEqual(self.detection_object.object_type, self.predicted_type)
        self.assertIsNone(self.detection_object.original_object_type)

    def test_is_set_by_the_detection_update(self):
        DetectionService.update_detection_object_type(
            detection=self.detection,
            object_type_uuid=str(self.user_type.uuid),
            user=self.user,
        )

        self.detection_object.refresh_from_db()
        self.assertEqual(
            self.detection_object.original_object_type, self.predicted_type
        )

    def test_is_set_by_the_bulk_update(self):
        DetectionBulkUpdateService(user=self.user).update_multiple_detections(
            detections=[self.detection],
            update_data={"object_type_uuid": str(self.user_type.uuid)},
        )

        self.detection_object.refresh_from_db()
        self.assertEqual(self.detection_object.object_type, self.user_type)
        self.assertEqual(
            self.detection_object.original_object_type, self.predicted_type
        )


class BackfillOriginalObjectTypeTests(BaseTestCase):
    """Migration 0152, from the objects' history."""

    def setUp(self):
        super().setUp()
        self.predicted_type = create_object_type(name="Mobil-home")
        self.user_type = create_object_type(name="Greenhouse")

    def _backfilled(self, detection_object):
        DetectionObject.objects.filter(id=detection_object.id).update(
            original_object_type=None
        )
        with connection.cursor() as cursor:
            cursor.execute(BACKFILL_SQL)
        detection_object.refresh_from_db()
        return detection_object.original_object_type

    def test_takes_the_first_type_of_a_retyped_object(self):
        detection_object = create_detection_object(object_type=self.predicted_type)
        detection_object.comment = "seen on site"
        detection_object.save()
        detection_object.object_type = self.user_type
        detection_object.save()

        self.assertEqual(self._backfilled(detection_object), self.predicted_type)

    def test_leaves_an_object_whose_type_never_changed(self):
        detection_object = create_detection_object(object_type=self.predicted_type)
        detection_object.comment = "seen on site"
        detection_object.save()

        self.assertIsNone(self._backfilled(detection_object))

    def test_leaves_an_object_back_to_its_first_type(self):
        detection_object = create_detection_object(object_type=self.predicted_type)
        detection_object.object_type = self.user_type
        detection_object.save()
        detection_object.object_type = self.predicted_type
        detection_object.save()

        self.assertIsNone(self._backfilled(detection_object))
