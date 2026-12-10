import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from django.core.management.base import BaseCommand, CommandError
from core.management.base import CommandRunTrackerMixin
from django.db import connection

from core.constants.geo import SRID
from core.models.detection import Detection, DetectionSource
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionData,
    DetectionValidationStatus,
)
from core.services.detections_schema import (
    DetectionRowSerializer,
    DetectionsSchemaService,
    InferenceFilter,
)
from core.models.detection_object import DetectionObject
from django.contrib.gis.geos import GEOSGeometry
from django.contrib.gis.db.models.functions import Centroid


from core.models.geo_commune import GeoCommune
from core.models.geo_custom_zone import GeoCustomZone
from core.models.geo_department import GeoDepartment
from core.models.geo_epci import GeoEpci
from core.models.geo_zone import GeoZone, GeoZoneType
from core.models.object_type import ObjectType
from core.models.parcel import Parcel
from core.models.tile import TILE_DEFAULT_ZOOM, Tile
from core.models.tile_set import TileSet, TileSetStatus
from core.models.user import User
from core.constants.detection import PERCENTAGE_SAME_DETECTION_THRESHOLD
from core.services.detection import DetectionService
from core.services.detection_process import DetectionProcessService
from core.services.prescription import PrescriptionService
from core.utils.logs_helpers import log_command_event, log_command_progress
from core.utils.string import normalize
from core.utils.cache import invalidate_count_caches
from core.services.deployed_data import DeployedDataService
from simple_history.utils import bulk_create_with_history

USER_REVIEWER_MAIL = "user.reviewer.default.aigle@aigle.beta.gouv.fr"
INSERT_BATCH_SIZE = 10000


def slippy_tile_xy(lon: float, lat: float, z: int) -> tuple[int, int]:
    # Tile.geometry is ST_TileEnvelope(z, x, y), so the standard slippy-map
    # formula yields the exact tile containing a centroid — an indexed (x, y, z)
    # lookup instead of a per-row GiST polygon scan over tens of millions of tiles.
    n = 2**z
    x = int(math.floor((lon + 180.0) / 360.0 * n))
    y = int(
        math.floor((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    )
    return x, y


def log_event(info: str):
    log_command_event(command_name="import_detections", info=info)


class Command(CommandRunTrackerMixin, BaseCommand):
    help = "Import detections from CSV"
    start_time: datetime
    object_types_map: Dict[str, ObjectType]
    user_reviewer: User

    detection_objects_to_insert: List[DetectionObject]
    detection_datas_to_insert: List[DetectionData]
    detections_to_insert: List[Detection]

    total_inserted_detections: int
    total: Optional[int]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.start_time = datetime.now()
        self.start_monotonic = time.monotonic()

        self.object_types_map = None
        self._user_reviewer = None

        self.detection_objects_to_insert = []
        self.detection_datas_to_insert = []
        self.detections_to_insert = []

        self.total_inserted_detections = 0

        self.total = None

    @property
    def user_reviewer(self):
        """Lazy load user reviewer to avoid querying during command discovery."""
        if self._user_reviewer is None:
            self._user_reviewer = User.objects.get(email=USER_REVIEWER_MAIL)
        return self._user_reviewer

    def _initialize_object_types_map(self):
        if self.object_types_map is None:
            all_object_types = ObjectType.objects.all()
            self.object_types_map = {
                normalize(object_type.name): object_type
                for object_type in all_object_types
            }

    def add_arguments(self, parser):
        parser.add_argument("--tile-set-id", type=int, required=True)
        parser.add_argument("--clean-step", type=bool, default=False)
        parser.add_argument("--batch-id", type=str, required=True)
        parser.add_argument(
            "--activate-tile-set",
            action="store_true",
            default=False,
            help=(
                "Flip the tile set to VISIBLE once the import completes. The deploy "
                "creates its tile sets DEACTIVATED so users never see a half-imported "
                "millesime, and passes this only for the tile sets it created."
            ),
        )

    def check_object_types(self, inference_filter: InferenceFilter):
        object_types = DetectionsSchemaService.get_distinct_object_types(
            inference_filter
        )
        object_types_unknown = set(object_types).difference(
            set(self.object_types_map.keys())
        )

        if len(object_types_unknown) > 0:
            raise CommandError("Unknown object types in the specified batch")

    def get_batch(self, batch_id: str) -> Dict[str, Any]:
        # batch_id references detections.batch.id.
        batch = DetectionsSchemaService.get_batch(batch_id)

        if batch is None:
            raise CommandError(f"Batch not found for batch id: {batch_id}")

        return batch

    def handle(self, *args, **options):
        self._initialize_object_types_map()

        tile_set_id = options["tile_set_id"]
        self.clean_step = options["clean_step"]
        self.batch_id = options.get("batch_id") or datetime.now().strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        # Row-level idempotency: re-deploying a batch (or a Celery re-delivery of a long
        # import) replays every source row, so skip the ones already imported FOR THIS
        # BATCH. UniqueConstraint(batch_id, import_id) is the DB backstop; this set must
        # match it exactly — scoping it on `deleted` would let a soft-deleted row through
        # and its IntegrityError would abort the whole 10k-row flush, not just that row.
        self.imported_import_ids = set(
            Detection.objects.filter(
                batch_id=str(self.batch_id), import_id__isnull=False
            ).values_list("import_id", flat=True)
        )
        self.skipped_already_imported = 0
        self.linked_to_retyped_objects = 0

        inference_filter = InferenceFilter(batch_id=self.batch_id)

        self.check_object_types(inference_filter)

        batch = self.get_batch(self.batch_id)
        log_event(
            f"Starting importing detections for batch: {self.batch_id} (name: {batch['batch_name']})"
        )

        self.tile_set = TileSet.objects.get(id=tile_set_id)
        TileSet.objects.filter(id=self.tile_set.id).update(
            last_import_started_at=self.start_time, last_import_ended_at=None
        )

        log_event(f"TileSet found: {self.tile_set.name}")

        self.total = DetectionsSchemaService.count_inferences(inference_filter)
        detection_rows_to_insert = DetectionsSchemaService.get_inference_rows(
            inference_filter
        )

        for row in detection_rows_to_insert:
            self.queue_detection(row)
            self.insert_detections()

        self.insert_detections(force=True)
        if self.skipped_already_imported:
            log_event(
                f"Skipped {self.skipped_already_imported} row(s) already imported "
                f"for batch {self.batch_id}"
            )
        if self.linked_to_retyped_objects:
            log_event(
                f"Linked {self.linked_to_retyped_objects} detection(s) to an object "
                "whose type a user changed"
            )
        TileSet.objects.filter(id=self.tile_set.id).update(
            last_import_ended_at=datetime.now()
        )

        DetectionProcessService.merge_double_detections(tile_set_id=self.tile_set.id)

        self.associate_detections_to_custom_zones()

        # associate_detections_to_custom_zones writes the geo_custom_zones M2M via raw
        # SQL (bypasses signals), so invalidate counts once for the whole import.
        invalidate_count_caches()

        # New detections change every figure on the SUPER_ADMIN deployed-data dashboard,
        # whose cache is version-gated and otherwise only refreshed by
        # warm_deployed_data_cache. Refresh once at the end (invalidate + recompute, so the
        # cache is never left cold) when this import actually inserted anything.
        if self.total_inserted_detections:
            log_event("Refreshing deployed-data cache after detections import")
            DeployedDataService.refresh_cache()

        if options["activate_tile_set"]:
            # .save(), not .update(): post_save invalidates the 24h tileset-filter cache.
            # Without it the layer would appear on the map while its detections stay
            # filtered out — worse than staying hidden.
            self.tile_set.tile_set_status = TileSetStatus.VISIBLE
            self.tile_set.save(update_fields=["tile_set_status", "updated_at"])
            log_event(f"TileSet now VISIBLE: {self.tile_set.name}")

        log_event(f"Detections import finished for batch: {self.batch_id}")

    def queue_detection(self, detection_row: Dict[str, Any]):
        geometry_raw = detection_row.pop("geometry")

        if not geometry_raw:
            raise CommandError("Missing geometry for detection")

        object_type_raw = detection_row.get("object_type", None)

        if not object_type_raw:
            raise CommandError("Missing object type for detection")

        object_type = self.object_types_map[object_type_raw]

        if not object_type:
            raise CommandError(f"Unknown object type: {object_type_raw}")

        geometry = GEOSGeometry(geometry_raw, srid=SRID)

        serializer = DetectionRowSerializer(data=detection_row)
        if not serializer.is_valid():
            log_event(
                f"Invalid detection row: {detection_row}, errors: {
                    serializer.errors} skipping..."
            )
            return

        serialized_detection = serializer.validated_data

        # Before any geometry/parcel work — the expensive part of this function.
        if serialized_detection["id"] in self.imported_import_ids:
            self.skipped_already_imported += 1
            return
        self.imported_import_ids.add(serialized_detection["id"])

        if self.clean_step:
            linked_detections_to_insert = [
                detection
                for detection in self.detections_to_insert
                if detection.geometry.intersects(geometry)
                and object_type.id
                in (
                    detection.detection_object.object_type_id,
                    detection.detection_object.original_object_type_id,
                )
            ]
            if linked_detections_to_insert:
                for linked_detection in linked_detections_to_insert:
                    if (
                        geometry.intersection(linked_detection.geometry).area
                        > geometry.area * PERCENTAGE_SAME_DETECTION_THRESHOLD
                        or linked_detection.geometry.intersection(geometry).area
                        > geometry.area * PERCENTAGE_SAME_DETECTION_THRESHOLD
                    ):
                        log_event(f"Detection already exists in tileset {
                            self.tile_set.name} and is going to be inserted. Skipping...")
                        return

        if self.clean_step:
            linked_detections = DetectionService.get_linked_detections(
                detection_geometry=geometry,
                object_type_id=object_type.id,
                exclude_tile_set_ids=[],
                match_original_object_type=True,
            )

            # WE DO NOT FILTER OUT DETECTIONS THAT ARE NOT IN THE SAME TILE SET ANYMORE

            linked_detection_same_tileset = next(
                (
                    detection
                    for detection in linked_detections
                    if detection.tile_set_id == self.tile_set.id
                ),
                None,
            )

            if linked_detection_same_tileset:
                log_event(f"Detection already exists in tileset {self.tile_set.name}, id: {
                    linked_detection_same_tileset.id}. Skipping...")
                return
        else:
            linked_detections = DetectionService.get_linked_detections(
                detection_geometry=geometry,
                object_type_id=object_type.id,
                exclude_tile_set_ids=[self.tile_set.id],
                match_original_object_type=True,
            )

        # centroid (DB expression) still feeds the parcel/commune ST_Contains lookups below
        centroid = Centroid(geometry)
        tile_x, tile_y = slippy_tile_xy(
            geometry.centroid.x, geometry.centroid.y, TILE_DEFAULT_ZOOM
        )
        tile = Tile.objects.filter(x=tile_x, y=tile_y, z=TILE_DEFAULT_ZOOM).first()

        if not tile:
            if serialized_detection.get("tile_x") and serialized_detection.get(
                "tile_y"
            ):
                tile = Tile.objects.filter(
                    x=serialized_detection["tile_x"],
                    y=serialized_detection["tile_y"],
                    z=TILE_DEFAULT_ZOOM,
                ).first()

                if not tile:
                    tile = Tile.objects.create(
                        x=serialized_detection["tile_x"],
                        y=serialized_detection["tile_y"],
                        z=TILE_DEFAULT_ZOOM,
                    )
            else:
                log_event("Tile not found for detection, skipping...")
                return

        detection_data = DetectionData(
            detection_control_status=serialized_detection["detection_control_status"],
            detection_validation_status=serialized_detection[
                "detection_validation_status"
            ],
            detection_prescription_status=serialized_detection[
                "detection_prescription_status"
            ],
        )

        if serialized_detection["user_reviewed"]:
            detection_data.user_last_update = self.user_reviewer

        if linked_detections:
            linked_detection = linked_detections[0]
            detection_object = linked_detection.detection_object

            # the model predicts again the type a user corrected: the object keeps the
            # user's type
            if detection_object.object_type_id != object_type.id:
                self.linked_to_retyped_objects += 1

            if not detection_object.address and serialized_detection["address"]:
                detection_object.address = serialized_detection["address"]
                detection_object.save()

            if not detection_data.detection_validation_status:
                detection_data.detection_validation_status = (
                    linked_detection.detection_data.detection_validation_status
                )

            if not detection_data.detection_control_status:
                detection_data.set_detection_control_status(
                    linked_detection.detection_data.detection_control_status
                )
        else:
            parcel = (
                Parcel.objects.filter(geometry__contains=centroid)
                .select_related("commune")
                .defer("geometry", "commune__geometry")
                .first()
            )

            commune_id = None
            if parcel and parcel.commune:
                commune_id = parcel.commune.id
            else:
                commune_ids = (
                    GeoZone.objects.filter(
                        geo_zone_type=GeoZoneType.COMMUNE, geometry__contains=centroid
                    )
                    .values_list("id")
                    .first()
                )

                if commune_ids:
                    commune_id = commune_ids[0]

            detection_object = DetectionObject(
                object_type=object_type,
                parcel=parcel,
                commune_id=commune_id,
                address=serialized_detection["address"],
                batch_id=self.batch_id,
                import_id=serialized_detection["id"],
            )
            self.detection_objects_to_insert.append(detection_object)

            if not detection_data.detection_control_status:
                detection_data.set_detection_control_status(
                    DetectionControlStatus.NOT_CONTROLLED
                )

            if not detection_data.detection_validation_status:
                detection_data.detection_validation_status = (
                    DetectionValidationStatus.DETECTED_NOT_VERIFIED
                )

        detection = Detection(
            geometry=geometry,
            score=serialized_detection["score"],
            detection_source=serialized_detection["detection_source"]
            or DetectionSource.ANALYSIS,
            auto_prescribed=False,
            tile=tile,
            tile_set=self.tile_set,
            detection_data=detection_data,
            batch_id=self.batch_id,
            import_id=serialized_detection["id"],
        )

        detection.detection_object = detection_object

        self.detection_datas_to_insert.append(detection_data)
        self.detections_to_insert.append(detection)

    def insert_detections(self, force=False):
        if (
            not force
            and len(self.detections_to_insert) < INSERT_BATCH_SIZE
            and len(self.detection_datas_to_insert) < INSERT_BATCH_SIZE
            and len(self.detection_objects_to_insert) < INSERT_BATCH_SIZE
        ):
            return

        log_event(f"Inserting {len(self.detections_to_insert)} detections")

        bulk_create_with_history(self.detection_objects_to_insert, DetectionObject)
        bulk_create_with_history(self.detection_datas_to_insert, DetectionData)
        bulk_create_with_history(self.detections_to_insert, Detection)

        # Re-fetch the distinct objects with their detections/tile_set/detection_data
        # prefetched — compute_prescription reads all three, so the in-memory objects
        # would otherwise trigger a fresh query storm per detection.
        object_ids = list(
            {detection.detection_object.id for detection in self.detections_to_insert}
        )
        detection_objects = (
            DetectionObject.objects.filter(id__in=object_ids)
            .select_related("object_type")
            .prefetch_related(
                "detections", "detections__detection_data", "detections__tile_set"
            )
        )

        for detection_object in detection_objects:
            PrescriptionService.compute_prescription(detection_object=detection_object)

        self.total_inserted_detections += len(self.detections_to_insert)

        if self.total:
            log_command_progress(
                "import_detections",
                self.total_inserted_detections,
                self.total,
                self.start_monotonic,
            )
        else:
            # File imports have no upfront row count — log the running tally only.
            log_event(f"Inserted {
                self.total_inserted_detections} detections in total")
            log_event(f"Elapsed time: {datetime.now() - self.start_time}")

        self.detection_objects_to_insert = []
        self.detection_datas_to_insert = []
        self.detections_to_insert = []

    def _get_tile_set_geo_zone_ids_with_ancestors(self) -> List[int]:
        tile_set_geo_zones = list(
            self.tile_set.geo_zones.values_list("id", "geo_zone_type")
        )

        geo_zone_ids = set(gz[0] for gz in tile_set_geo_zones)
        commune_ids = [
            gz[0] for gz in tile_set_geo_zones if gz[1] == GeoZoneType.COMMUNE
        ]
        epci_ids = [gz[0] for gz in tile_set_geo_zones if gz[1] == GeoZoneType.EPCI]
        department_ids = [
            gz[0] for gz in tile_set_geo_zones if gz[1] == GeoZoneType.DEPARTMENT
        ]

        if commune_ids:
            communes_data = GeoCommune.objects.filter(id__in=commune_ids).values_list(
                "department_id", "department__region_id", "epci_id"
            )
            for dept_id, region_id, epci_id in communes_data:
                geo_zone_ids.add(dept_id)
                geo_zone_ids.add(region_id)
                department_ids.append(dept_id)
                if epci_id:
                    geo_zone_ids.add(epci_id)

        if epci_ids:
            epcis_data = GeoEpci.objects.filter(id__in=epci_ids).values_list(
                "department_id", "department__region_id"
            )
            for dept_id, region_id in epcis_data:
                geo_zone_ids.add(dept_id)
                geo_zone_ids.add(region_id)
                department_ids.append(dept_id)

            # Also DESCEND to the member communes: an EPCI-scoped tile set must still
            # pick up custom zones labelled with one of its communes. Ancestors alone
            # would silently skip every commune-scoped zone à enjeux.
            geo_zone_ids.update(
                GeoCommune.objects.filter(epci_id__in=epci_ids).values_list(
                    "id", flat=True
                )
            )

        if department_ids:
            region_ids = GeoDepartment.objects.filter(
                id__in=department_ids
            ).values_list("region_id", flat=True)
            geo_zone_ids.update(region_ids)

        return list(geo_zone_ids)

    def associate_detections_to_custom_zones(self):
        tile_set_geo_zone_ids = self._get_tile_set_geo_zone_ids_with_ancestors()

        custom_zones = (
            GeoCustomZone.objects.filter(
                geo_zones__id__in=tile_set_geo_zone_ids,
                geometry__isnull=False,
            )
            .distinct()
            .defer("geometry")
        )

        if not custom_zones:
            log_event("No custom zones found for this tile set")
            return

        log_event(f"Associating detections to {len(custom_zones)} custom zones")

        for zone in custom_zones:
            log_event(f"Associating detections to custom zone: {zone.name}")

            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO core_detectionobject_geo_custom_zones (detectionobject_id, geocustomzone_id)
                    SELECT DISTINCT
                        dobj.id AS detectionobject_id,
                        %s AS geocustomzone_id
                    FROM
                        core_detectionobject dobj
                        JOIN core_detection detec ON detec.detection_object_id = dobj.id
                    WHERE
                        detec.batch_id = %s AND
                        detec.tile_set_id = %s AND
                        ST_Covers(
                            (
                                SELECT geozone.geometry
                                FROM core_geozone geozone
                                WHERE id = %s
                            ),
                            detec.geometry
                        )
                    ON CONFLICT DO NOTHING
                    """,
                    [zone.id, self.batch_id, self.tile_set.id, zone.id],
                )

            log_event(f"Done associating detections to custom zone: {zone.name}")
