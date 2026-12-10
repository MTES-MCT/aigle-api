"""`DetectionObject.original_object_type`: the type an object had before a user changed
it, NULL while it is the current one. The import reads it to link the detections of the
next millésimes."""

import datetime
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
    create_tile_set,
)
from core.tests.fixtures.users import create_super_admin

BACKFILL_SQL = import_module(
    "core.migrations.0152_backfill_original_object_type"
).BACKFILL_SQL
sia_migration = import_module(
    "core.migrations.0153_backfill_original_object_type_from_sia"
)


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


class BackfillOriginalObjectTypeFromSiaTests(BaseTestCase):
    """Migration 0153, from the SIA retypes of the Hérault and Gard objects."""

    def setUp(self):
        super().setUp()
        self.caravan = create_object_type(name="Caravane")
        self.hard_building = create_object_type(name="Construction en dur")
        self.mobile_home = create_object_type(name="Mobil-home")
        self.tile_set_2018 = create_tile_set(
            name="SIA 2018", date=datetime.date(2018, 1, 1)
        )
        self.tile_set_2021 = create_tile_set(
            name="SIA 2021", date=datetime.date(2021, 1, 1)
        )

    def _sia_object(self, object_type, detections):
        detection_object = create_detection_object(object_type=object_type)
        for tile_set, batch_id, import_id, *deleted in detections:
            create_detection(
                detection_object=detection_object,
                tile_set=tile_set,
                batch_id=batch_id,
                import_id=import_id,
                deleted=bool(deleted),
            )
        return detection_object

    def _retype_and_set_back(self, detection_object, object_type):
        first_type = detection_object.object_type
        detection_object.object_type = object_type
        detection_object.save()
        detection_object.object_type = first_type
        detection_object.save()

    def _backfilled(self, detection_object, retyped_detections):
        with connection.cursor() as cursor:
            sia_migration.backfill_herault(cursor, retyped_detections)
        detection_object.refresh_from_db()
        return detection_object.original_object_type

    def test_takes_the_type_predicted_before_the_sia_retype(self):
        detection_object = self._sia_object(
            self.hard_building, [(self.tile_set_2021, "sia_2021_herault", 101)]
        )

        original_object_type = self._backfilled(
            detection_object, [(101, "Caravane", "Construction en dur")]
        )

        self.assertEqual(original_object_type, self.caravan)
        self.assertEqual(detection_object.object_type, self.hard_building)

    def test_reads_the_most_recent_sia_detection(self):
        detection_object = self._sia_object(
            self.hard_building,
            [
                (self.tile_set_2018, "sia_2018_herault", 201),
                (self.tile_set_2021, "sia_2021_herault", 202),
            ],
        )

        self.assertIsNone(
            self._backfilled(
                detection_object, [(201, "Caravane", "Construction en dur")]
            )
        )
        self.assertEqual(
            self._backfilled(
                detection_object, [(202, "Mobil-home", "Construction en dur")]
            ),
            self.mobile_home,
        )

    def test_skips_a_deleted_detection(self):
        detection_object = self._sia_object(
            self.hard_building,
            [
                (self.tile_set_2018, "sia_2018_herault", 251),
                (self.tile_set_2021, "sia_2021_herault", 252, "deleted"),
            ],
        )

        self.assertEqual(
            self._backfilled(
                detection_object, [(251, "Caravane", "Construction en dur")]
            ),
            self.caravan,
        )

    def test_leaves_an_object_retyped_on_our_side(self):
        detection_object = self._sia_object(
            self.mobile_home, [(self.tile_set_2021, "sia_2021_herault", 301)]
        )
        detection_object.original_object_type = self.hard_building
        detection_object.save()

        self.assertEqual(
            self._backfilled(
                detection_object, [(301, "Caravane", "Construction en dur")]
            ),
            self.hard_building,
        )

    def test_leaves_an_object_whose_type_differs_from_the_sia_one(self):
        detection_object = self._sia_object(
            self.mobile_home, [(self.tile_set_2021, "sia_2021_herault", 401)]
        )

        self.assertIsNone(
            self._backfilled(
                detection_object, [(401, "Caravane", "Construction en dur")]
            )
        )

    def test_leaves_an_object_retyped_and_set_back_on_our_side(self):
        detection_object = self._sia_object(
            self.hard_building, [(self.tile_set_2021, "sia_2021_herault", 451)]
        )
        self._retype_and_set_back(detection_object, self.mobile_home)

        self.assertIsNone(
            self._backfilled(
                detection_object, [(451, "Caravane", "Construction en dur")]
            )
        )

    def test_leaves_the_other_batches(self):
        detection_object = self._sia_object(
            self.hard_building, [(self.tile_set_2021, "sia_2021_gard", 501)]
        )

        self.assertIsNone(
            self._backfilled(
                detection_object, [(501, "Caravane", "Construction en dur")]
            )
        )

    def _gard_backfilled(self, detection_object, retyped_objects):
        with connection.cursor() as cursor:
            sia_migration.backfill_gard(cursor, retyped_objects)
        detection_object.refresh_from_db()
        return detection_object.original_object_type

    def test_takes_the_predicted_type_of_a_listed_gard_object(self):
        detection_object = create_detection_object(object_type=self.hard_building)

        self.assertEqual(
            self._gard_backfilled(
                detection_object,
                [(str(detection_object.uuid), "Caravane", "Construction en dur")],
            ),
            self.caravan,
        )

    def test_leaves_a_gard_object_retyped_on_our_side(self):
        detection_object = create_detection_object(object_type=self.mobile_home)

        self.assertIsNone(
            self._gard_backfilled(
                detection_object,
                [(str(detection_object.uuid), "Caravane", "Construction en dur")],
            )
        )

    def test_leaves_a_gard_object_retyped_and_set_back_on_our_side(self):
        detection_object = create_detection_object(object_type=self.hard_building)
        self._retype_and_set_back(detection_object, self.mobile_home)

        self.assertIsNone(
            self._gard_backfilled(
                detection_object,
                [(str(detection_object.uuid), "Caravane", "Construction en dur")],
            )
        )

    def test_ignores_a_history_type_that_no_longer_exists(self):
        replaced_type = create_object_type(name="Construction légère")
        detection_object = create_detection_object(object_type=replaced_type)
        DetectionObject.objects.filter(id=detection_object.id).update(
            object_type=self.hard_building
        )
        replaced_type.delete()

        self.assertEqual(
            self._gard_backfilled(
                detection_object,
                [(str(detection_object.uuid), "Caravane", "Construction en dur")],
            ),
            self.caravan,
        )

    def test_data_files_map_every_sia_type(self):
        for path, key_column, count in [
            (sia_migration.HERAULT_DATA_FILE, "import_id", 15372),
            (sia_migration.GARD_DATA_FILE, "object_uuid", 1928),
        ]:
            rows = sia_migration.read_data_file(path, key_column)

            self.assertEqual(len(rows), count)
            self.assertEqual(len({key for key, _, _ in rows}), count)
            self.assertTrue(
                all(predicted != validated for _, predicted, validated in rows)
            )

    def test_refuses_to_run_when_a_sia_object_type_is_missing(self):
        with connection.cursor() as cursor:
            sia_migration.check_object_types(cursor)

            self._sia_object(
                self.hard_building, [(self.tile_set_2021, "sia_2021_herault", 601)]
            )
            with self.assertRaises(RuntimeError):
                sia_migration.check_object_types(cursor)

            for name in sia_migration.SIA_OBJECT_TYPES.values():
                create_object_type(name=name)
            sia_migration.check_object_types(cursor)
