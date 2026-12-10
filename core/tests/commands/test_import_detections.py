"""Tests for `import_detections`: re-deploy safety, tile set reveal, and the linking of a
detection to the object of an earlier millésime.

Re-deploying a batch replays every source row, so the command skips the rows it already
imported for that batch_id and UniqueConstraint(batch_id, import_id) backstops it at the
DB level. It also owns the tile set's reveal: the deploy creates tile sets DEACTIVATED
and passes --activate-tile-set so they only turn VISIBLE once the import completes.
"""

from unittest.mock import patch

from django.contrib.gis.geos import GEOSGeometry
from django.core.management import call_command
from django.db import IntegrityError, transaction

from core.management.commands.import_detections import slippy_tile_xy
from core.constants.geo import SRID
from core.models.detection import Detection, DetectionSource
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionValidationStatus,
)
from core.models.detection_object import DetectionObject
from core.models.tile import TILE_DEFAULT_ZOOM
from core.models.tile_set import TileSet, TileSetStatus
from core.tests.base import BaseTestCase
from core.tests.fixtures.detection_data import (
    create_detection,
    create_detection_data,
    create_detection_object,
    create_object_type,
    create_tile,
    create_tile_set,
)

SCHEMA_SERVICE = "core.services.detections_schema.DetectionsSchemaService"
MERGE = (
    "core.services.detection_process.DetectionProcessService.merge_double_detections"
)
REFRESH_CACHE = "core.services.deployed_data.DeployedDataService.refresh_cache"

# distinct from create_detection_object's default type, so a pre-existing detection at
# the same spot is never linked to the imported one
OBJECT_TYPE_NAME = "Swimming Pool"
GEOMETRY = (
    "POLYGON ((3.88 43.61, 3.8801 43.61, 3.8801 43.6101, 3.88 43.6101, 3.88 43.61))"
)
CENTROID_LON, CENTROID_LAT = 3.88005, 43.61005


def _inference_row(import_id, **fields):
    return {
        "id": import_id,
        "score": 0.9,
        "address": None,
        "object_type": OBJECT_TYPE_NAME.lower(),
        "geometry": GEOMETRY,
        **fields,
    }


def _run(tile_set, batch_id, rows, **kwargs):
    """Run the command with the detections schema (absent from the test DB) mocked out."""
    with (
        patch(f"{SCHEMA_SERVICE}.get_distinct_object_types", return_value=[]),
        patch(f"{SCHEMA_SERVICE}.get_batch", return_value={"batch_name": "x"}),
        patch(f"{SCHEMA_SERVICE}.count_inferences", return_value=len(rows)),
        patch(f"{SCHEMA_SERVICE}.get_inference_rows", return_value=rows),
        patch(MERGE),
        patch(REFRESH_CACHE),
    ):
        call_command(
            "import_detections",
            tile_set_id=tile_set.id,
            batch_id=batch_id,
            **kwargs,
        )


class ImportDetectionsIdempotencyTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        create_object_type(name=OBJECT_TYPE_NAME)
        # the detection lands on this tile; without it every row is silently dropped
        tile_x, tile_y = slippy_tile_xy(CENTROID_LON, CENTROID_LAT, TILE_DEFAULT_ZOOM)
        create_tile(x=tile_x, y=tile_y, z=TILE_DEFAULT_ZOOM)

    def test_imports_a_new_inference_row(self):
        """Positive control: without it the skip test below would prove nothing."""
        tile_set = create_tile_set(name="ts-new")

        _run(tile_set, "batch-new", [_inference_row(42)])

        self.assertEqual(Detection.objects.get(batch_id="batch-new").import_id, 42)

    def test_skips_rows_already_imported_for_the_batch(self):
        tile_set = create_tile_set(name="ts-skip")
        create_detection(batch_id="batch-done", tile_set=tile_set, import_id=42)

        _run(tile_set, "batch-done", [_inference_row(42)])

        self.assertEqual(Detection.objects.filter(batch_id="batch-done").count(), 1)

    def test_imports_only_the_rows_not_yet_imported(self):
        tile_set = create_tile_set(name="ts-partial")
        create_detection(batch_id="batch-partial", tile_set=tile_set, import_id=42)

        _run(tile_set, "batch-partial", [_inference_row(42), _inference_row(43)])

        self.assertEqual(
            sorted(
                Detection.objects.filter(batch_id="batch-partial").values_list(
                    "import_id", flat=True
                )
            ),
            [42, 43],
        )

    def test_duplicate_batch_and_import_id_is_rejected_by_the_database(self):
        tile_set = create_tile_set(name="ts-constraint")
        create_detection(batch_id="batch-uniq", tile_set=tile_set, import_id=1)

        with self.assertRaises(IntegrityError), transaction.atomic():
            create_detection(batch_id="batch-uniq", tile_set=tile_set, import_id=1)

    def test_same_import_id_in_another_batch_is_allowed(self):
        """import_id is only unique within a batch: batches copied from another
        environment reuse that environment's core_detection ids, which do collide."""
        tile_set = create_tile_set(name="ts-other-batch")
        create_detection(batch_id="batch-a", tile_set=tile_set, import_id=1)
        create_detection(batch_id="batch-b", tile_set=tile_set, import_id=1)

        self.assertEqual(Detection.objects.filter(import_id=1).count(), 2)


class ImportDetectionsActivationTests(BaseTestCase):
    def test_activate_tile_set_makes_it_visible_when_the_import_completes(self):
        tile_set = create_tile_set(
            name="ts-activate", tile_set_status=TileSetStatus.DEACTIVATED
        )

        _run(tile_set, "batch-activate", [], activate_tile_set=True)

        self.assertEqual(
            TileSet.objects.get(id=tile_set.id).tile_set_status, TileSetStatus.VISIBLE
        )

    def test_status_is_untouched_without_the_flag(self):
        """A deploy onto a REUSED tile set never passes the flag: the tile set may
        already have users, so its status must not change."""
        tile_set = create_tile_set(
            name="ts-no-activate", tile_set_status=TileSetStatus.HIDDEN
        )

        _run(tile_set, "batch-no-activate", [])

        self.assertEqual(
            TileSet.objects.get(id=tile_set.id).tile_set_status, TileSetStatus.HIDDEN
        )


class ImportDetectionsSourceTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        create_object_type(name=OBJECT_TYPE_NAME)
        tile_x, tile_y = slippy_tile_xy(CENTROID_LON, CENTROID_LAT, TILE_DEFAULT_ZOOM)
        create_tile(x=tile_x, y=tile_y, z=TILE_DEFAULT_ZOOM)

    def _imported_source(self, batch_id, **fields):
        _run(
            create_tile_set(name=f"ts-{batch_id}"),
            batch_id,
            [_inference_row(1, **fields)],
        )
        return Detection.objects.get(batch_id=batch_id).detection_source

    def test_keeps_the_source_of_the_row(self):
        for source in [DetectionSource.BDTOPO, DetectionSource.OPEN_STREET_MAP]:
            with self.subTest(source=source):
                self.assertEqual(
                    self._imported_source(
                        f"batch-{source.lower()}", detection_source=source.value
                    ),
                    source,
                )

    def test_a_row_without_source_comes_from_the_analysis(self):
        for batch_id, fields in [
            ("batch-no-source", {}),
            ("batch-null-source", {"detection_source": None}),
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(
                    self._imported_source(batch_id, **fields),
                    DetectionSource.ANALYSIS,
                )

    def test_skips_a_row_with_an_unknown_source(self):
        tile_set = create_tile_set(name="ts-unknown-source")

        _run(
            tile_set,
            "batch-unknown-source",
            [_inference_row(1, detection_source="CADASTRE")],
        )

        self.assertFalse(
            Detection.objects.filter(batch_id="batch-unknown-source").exists()
        )


class ImportDetectionsRetypedObjectTests(BaseTestCase):
    """The model predicts again a type a user corrected: the detection joins the
    object, which keeps the user's type."""

    def setUp(self):
        super().setUp()
        self.predicted_type = create_object_type(name=OBJECT_TYPE_NAME)
        self.user_type = create_object_type(name="Greenhouse")
        self.other_type = create_object_type(name="Caravan")
        tile_x, tile_y = slippy_tile_xy(CENTROID_LON, CENTROID_LAT, TILE_DEFAULT_ZOOM)
        create_tile(x=tile_x, y=tile_y, z=TILE_DEFAULT_ZOOM)
        self.previous_tile_set = create_tile_set(name="ts-previous", date="2021-01-01")
        self.tile_set = create_tile_set(name="ts-latest", date="2024-01-01")

    def _previous_object(self, object_type, original_object_type=None, tile_set=None):
        detection_object = create_detection_object(
            object_type=object_type, original_object_type=original_object_type
        )
        create_detection(
            detection_object=detection_object,
            tile_set=tile_set or self.previous_tile_set,
            geometry=GEOSGeometry(GEOMETRY, srid=SRID),
            detection_data=create_detection_data(
                detection_validation_status=DetectionValidationStatus.SUSPECT,
                detection_control_status=DetectionControlStatus.CONTROLLED_FIELD,
            ),
        )
        return detection_object

    def _import(self, **fields):
        _run(self.tile_set, "batch-retyped", [_inference_row(1, **fields)])
        return Detection.objects.get(batch_id="batch-retyped")

    def test_links_to_the_object_a_user_retyped_from_the_predicted_type(self):
        retyped = self._previous_object(
            self.user_type, original_object_type=self.predicted_type
        )

        detection = self._import(
            detection_validation_status=None, detection_control_status=None
        )

        self.assertEqual(detection.detection_object_id, retyped.id)
        retyped.refresh_from_db()
        self.assertEqual(retyped.object_type, self.user_type)
        self.assertEqual(retyped.original_object_type, self.predicted_type)
        self.assertEqual(DetectionObject.objects.count(), 1)
        self.assertEqual(
            detection.detection_data.detection_validation_status,
            DetectionValidationStatus.SUSPECT,
        )
        self.assertEqual(
            detection.detection_data.detection_control_status,
            DetectionControlStatus.CONTROLLED_FIELD,
        )

    def test_creates_an_object_over_one_of_another_type_nobody_retyped(self):
        other = self._previous_object(self.other_type)

        detection = self._import()

        self.assertNotEqual(detection.detection_object_id, other.id)
        self.assertEqual(detection.detection_object.object_type, self.predicted_type)
        self.assertIsNone(detection.detection_object.original_object_type)

    def test_creates_an_object_over_one_retyped_from_a_third_type(self):
        retyped = self._previous_object(
            self.user_type, original_object_type=self.other_type
        )

        detection = self._import()

        self.assertNotEqual(detection.detection_object_id, retyped.id)
        self.assertEqual(detection.detection_object.object_type, self.predicted_type)

    def test_prefers_an_object_of_the_predicted_type_to_a_retyped_one(self):
        same_type = self._previous_object(
            self.predicted_type,
            tile_set=create_tile_set(name="ts-older", date="2018-01-01"),
        )
        self._previous_object(self.user_type, original_object_type=self.predicted_type)

        detection = self._import()

        self.assertEqual(detection.detection_object_id, same_type.id)
