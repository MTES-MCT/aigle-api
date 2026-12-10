"""Tests for the data-deployment endpoints (utils/data-deployment/).

Four listings — runs (one row per geozone/collectivity, not per run), batches
(flat, one row per batch), zae (grouped by department) and plans — plus the POST run
endpoints. They read the external `detections` schema (plan / run / batch / zae_layer)
which doesn't exist in the test database, so each test provisions those tables
(DDL is rolled back with the surrounding test transaction).
"""

from datetime import date
from unittest.mock import patch

from django.db import connection
from django.utils import timezone

from core.models.geo_custom_zone import GeoCustomZone, GeoCustomZoneStatus
from core.models.object_type_category import ObjectTypeCategory
from core.models.tile_set import TileSet, TileSetScheme, TileSetStatus, TileSetType
from core.models.user_group import UserGroup, UserGroupType
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.detection_data import create_detection, create_tile_set
from core.tests.fixtures.geo_data import (
    create_beziers_commune,
    create_gard_department,
    create_herault_department,
    create_montpellier_commune,
    create_montpellier_mediterranee_epci,
    create_occitanie_region,
)
from core.tests.fixtures.users import create_regular_user, create_super_admin
from core.utils.run_command import COMMANDS_AND_PARAMETERS_MAP, parse_parameters

ENDPOINT = "/api/utils/data-deployment/"
BATCHES_ENDPOINT = "/api/utils/data-deployment/batches/"
ZAE_ENDPOINT = "/api/utils/data-deployment/zae/"
RUN_ENDPOINT = "/api/utils/data-deployment/{geozone_id}/run/"
BATCH_RUN_ENDPOINT = "/api/utils/data-deployment/{geozone_id}/batch/{batch_id}/run/"
BATCH_RUN_ON_GEOZONE_ENDPOINT = "/api/utils/data-deployment/batch/{batch_id}/run/"
ZAE_RUN_ENDPOINT = "/api/utils/data-deployment/{geozone_id}/zae/{zae_id}/run/"
PLANS_ENDPOINT = "/api/utils/data-deployment/plans/"
PLAN_RUN_ENDPOINT = "/api/utils/data-deployment/plan/{plan_id}/run/"
RUN_COMMAND_PATH = "core.services.data_deployment.CommandAsyncService.run_command_async"


def _provision_schema():
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA IF NOT EXISTS detections")
        cursor.execute("DROP TABLE IF EXISTS detections.batch")
        cursor.execute("DROP TABLE IF EXISTS detections.run")
        cursor.execute("DROP TABLE IF EXISTS detections.zae_layer")
        cursor.execute("DROP TABLE IF EXISTS detections.plan")
        cursor.execute(
            """
            CREATE TABLE detections.plan (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                geozone_insee_code varchar NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                plan_status varchar NULL,
                plan_mode varchar NULL,
                plan_type varchar NULL
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE detections.run (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_name varchar NULL,
                run_type varchar NULL,
                status varchar NULL,
                geozone_id bigint NULL,
                created_at timestamptz NULL,
                src_image_year bigint NULL,
                plan_id bigint NULL
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE detections.batch (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                batch_name varchar NULL,
                created_at timestamptz NULL,
                batch_tiles_url varchar NULL,
                run_id bigint NULL
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE detections.zae_layer (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                layer_name varchar NULL,
                layer_type varchar NULL,
                layer_year int NULL,
                department_code varchar NULL,
                created_at timestamptz NULL
            )
            """
        )


def _insert_run(
    geozone_id,
    created_at="2024-01-01T00:00:00Z",
    src_image_year=2024,
    plan_id=None,
    run_name=None,
):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO detections.run (geozone_id, created_at, src_image_year, "
            "plan_id, run_name, run_type, status) "
            "VALUES (%s, %s, %s, %s, %s, 'Detection', 'done') RETURNING id",
            [geozone_id, created_at, src_image_year, plan_id, run_name],
        )
        return cursor.fetchone()[0]


def _insert_plan(
    geozone_insee_code,
    created_at="2024-01-01T00:00:00Z",
    plan_status="done",
    plan_type="detection",
):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO detections.plan (geozone_insee_code, created_at, "
            "plan_status, plan_mode, plan_type) "
            "VALUES (%s, %s, %s, 'deploy', %s) RETURNING id",
            [geozone_insee_code, created_at, plan_status, plan_type],
        )
        return cursor.fetchone()[0]


def _insert_batch(run_id, name, tiles_url=None, created_at="2024-01-01T00:00:00Z"):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO detections.batch (run_id, batch_name, batch_tiles_url, "
            "created_at) VALUES (%s, %s, %s, %s) RETURNING id",
            [run_id, name, tiles_url, created_at],
        )
        return cursor.fetchone()[0]


def _insert_zae(
    department_code,
    layer_type,
    layer_name,
    layer_year=2024,
    created_at="2024-01-01T00:00:00Z",
):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO detections.zae_layer (department_code, layer_type, "
            "layer_name, layer_year, created_at) VALUES (%s, %s, %s, %s, %s) "
            "RETURNING id",
            [department_code, layer_type, layer_name, layer_year, created_at],
        )
        return cursor.fetchone()[0]


class DataDeploymentViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def test_unauthenticated_returns_401(self):
        response = self.client.get(ENDPOINT)
        self.assertEqual(response.status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        response = self.client.get(ENDPOINT)
        self.assertEqual(response.status_code, 403)

    def test_lists_geozone_with_batches_and_zae(self):
        run_id = _insert_run(self.department.id)
        batch_id = _insert_batch(
            run_id,
            "batch-herault",
            tiles_url="s3://aigle-tiles/aerial/languedoc/2024_herault",
        )
        zae_id = _insert_zae("34", "zfee", "ZFEE Hérault")
        _insert_zae("30", "zi", "Other department")  # must not appear

        self.authenticate_user(create_super_admin())
        response = self.client.get(ENDPOINT)
        self.assertEqual(response.status_code, 200)

        data = response.json()
        self.assertEqual(data["count"], 1)
        geozone = data["results"][0]
        self.assertEqual(geozone["uuid"], str(self.department.id))
        self.assertEqual(geozone["geozoneName"], "Hérault")
        self.assertEqual(geozone["runIds"], [run_id])

        batch = geozone["batches"][0]
        self.assertEqual(batch["id"], batch_id)
        self.assertEqual(batch["runId"], run_id)
        self.assertEqual(batch["name"], "batch-herault")
        self.assertEqual(
            batch["tilesUrl"],
            "https://tiles.aigle.beta.gouv.fr/aerial/languedoc/2024_herault/{z}/{x}/{y}.webp",
        )
        self.assertEqual(batch["deployStatus"], "NOT_DEPLOYED")  # no detection imported

        self.assertEqual({z["name"] for z in geozone["zaeLayers"]}, {"ZFEE Hérault"})
        self.assertEqual(geozone["zaeLayers"][0]["id"], zae_id)
        self.assertEqual(
            geozone["zaeLayers"][0]["typeName"], "Zones à fort enjeu environnemental"
        )
        # no GeoCustomZone with that name -> not deployed
        self.assertEqual(geozone["zaeLayers"][0]["deployStatus"], "NOT_DEPLOYED")
        self.assertTrue(geozone["zaeLayers"][0]["createdAt"].startswith("2024-01-01"))

    def test_multiple_runs_same_geozone_collapse_to_one_row(self):
        run_old = _insert_run(self.department.id, created_at="2024-01-01T00:00:00Z")
        _insert_batch(run_old, "batch-old")
        run_new = _insert_run(self.department.id, created_at="2024-06-01T00:00:00Z")
        _insert_batch(run_new, "batch-new")

        self.authenticate_user(create_super_admin())
        data = self.client.get(ENDPOINT).json()

        self.assertEqual(data["count"], 1)  # one row per geozone, not per run
        geozone = data["results"][0]
        self.assertTrue(geozone["createdAt"].startswith("2024-06"))  # latest run
        self.assertEqual(geozone["runIds"], [run_new, run_old])  # newest first
        self.assertEqual(
            {(b["name"], b["runId"]) for b in geozone["batches"]},
            {("batch-old", run_old), ("batch-new", run_new)},
        )

    def test_commune_run_resolves_zae_via_parent_department(self):
        run_id = _insert_run(self.commune.id)
        _insert_batch(run_id, "batch-montpellier")
        _insert_zae("34", "zrf", "ZRF Hérault")

        self.authenticate_user(create_super_admin())
        geozone = self.client.get(ENDPOINT).json()["results"][0]
        self.assertEqual(geozone["geozoneName"], "Montpellier")
        self.assertEqual({z["name"] for z in geozone["zaeLayers"]}, {"ZRF Hérault"})

    def test_q_filters_geozones_by_batch_name(self):
        run_dept = _insert_run(self.department.id)
        _insert_batch(run_dept, "pools-2024")
        run_commune = _insert_run(self.commune.id)
        _insert_batch(run_commune, "caravans-2024")

        self.authenticate_user(create_super_admin())
        data = self.client.get(ENDPOINT, {"q": "pools"}).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["uuid"], str(self.department.id))

    def test_q_filters_geozones_by_batch_tiles_url(self):
        run_dept = _insert_run(self.department.id)
        # "languedoc" appears only in the tiles url, not the batch or geozone names
        _insert_batch(
            run_dept, "batch-a", tiles_url="s3://aigle-tiles/aerial/languedoc/2024"
        )
        run_commune = _insert_run(self.commune.id)
        _insert_batch(
            run_commune, "batch-b", tiles_url="s3://aigle-tiles/aerial/provence/2024"
        )

        self.authenticate_user(create_super_admin())
        data = self.client.get(ENDPOINT, {"q": "languedoc"}).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["uuid"], str(self.department.id))

    def test_q_matches_geozone_name_code_and_department(self):
        gard = create_gard_department(region=self.region)
        _insert_batch(_insert_run(self.commune.id), "batch-a")
        _insert_batch(_insert_run(gard.id), "batch-b")

        self.authenticate_user(create_super_admin())
        for q, expected in (
            ("montpellier", {self.commune.id}),  # geozone name, case-insensitive
            ("Hérault", {self.commune.id}),  # department name, accents ignored
            ("34172", {self.commune.id}),  # commune iso code
            ("341", {self.commune.id}),  # code prefix
            ("34", {self.commune.id}),  # department code
            ("30", {gard.id}),
            ("gard", {gard.id}),
        ):
            data = self.client.get(ENDPOINT, {"q": q}).json()
            self.assertEqual({int(r["uuid"]) for r in data["results"]}, expected, q)

    def test_q_matches_run_batch_and_plan_ids(self):
        plan_id = _insert_plan("34")
        run_dept = _insert_run(self.department.id, plan_id=plan_id)
        _insert_batch(run_dept, "batch-a")
        run_commune = _insert_run(self.commune.id)
        batch_commune = _insert_batch(run_commune, "batch-b")

        self.authenticate_user(create_super_admin())
        for q, expected in (
            (run_dept, self.department.id),
            (batch_commune, self.commune.id),
            (plan_id, self.department.id),
        ):
            # ids collide across tables in this tiny fixture: only check inclusion
            uuids = {
                int(r["uuid"])
                for r in self.client.get(ENDPOINT, {"q": str(q)}).json()["results"]
            }
            self.assertIn(expected, uuids, q)

    def test_q_by_batch_name_keeps_the_date_on_the_same_batch(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "pools", created_at="2023-01-01T00:00:00Z")
        _insert_batch(run_id, "other", created_at="2024-06-01T00:00:00Z")

        self.authenticate_user(create_super_admin())
        data = self.client.get(
            ENDPOINT, {"q": "pools", "batchCreatedAtMin": "2024-01-01"}
        ).json()
        self.assertEqual(data["count"], 0)

    def test_batch_created_at_min_filters_geozones(self):
        run_old = _insert_run(self.department.id)
        _insert_batch(run_old, "old", created_at="2023-01-01T00:00:00Z")
        run_new = _insert_run(self.commune.id)
        _insert_batch(run_new, "new", created_at="2024-06-01T00:00:00Z")

        self.authenticate_user(create_super_admin())
        data = self.client.get(ENDPOINT, {"batchCreatedAtMin": "2024-01-01"}).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["uuid"], str(self.commune.id))

    def test_batch_deployment_statuses(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "not-deployed")
        running = _insert_batch(run_id, "running")
        deployed = _insert_batch(run_id, "deployed")

        # detection exists, its tile set import hasn't finished -> DEPLOYMENT_RUNNING
        create_detection(
            batch_id=str(running),
            tile_set=create_tile_set(name="ts-running", last_import_ended_at=None),
        )
        # detection exists, its tile set import has finished -> DEPLOYED
        create_detection(
            batch_id=str(deployed),
            tile_set=create_tile_set(
                name="ts-deployed", last_import_ended_at=timezone.now()
            ),
        )

        self.authenticate_user(create_super_admin())
        batches = self.client.get(ENDPOINT).json()["results"][0]["batches"]
        status_by_name = {b["name"]: b["deployStatus"] for b in batches}
        self.assertEqual(status_by_name["not-deployed"], "NOT_DEPLOYED")
        self.assertEqual(status_by_name["running"], "DEPLOYMENT_RUNNING")
        self.assertEqual(status_by_name["deployed"], "DEPLOYED")

    def test_zae_deployment_status(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "batch")
        _insert_zae("34", "zfee", "Deployed zone")
        _insert_zae("34", "zrf", "Missing zone")

        # a GeoCustomZone imported from the zae layer (matched on import_layer_name,
        # not the admin-editable name) and attached to the layer's department -> DEPLOYED
        zone = GeoCustomZone.objects.create(
            name="Renamed by an admin",
            import_layer_name="Deployed zone",
            geometry=self.create_polygon(
                [(3.8, 43.5), (3.9, 43.5), (3.9, 43.6), (3.8, 43.6), (3.8, 43.5)]
            ),
        )
        zone.geo_zones.add(self.department)

        self.authenticate_user(create_super_admin())
        zae_layers = self.client.get(ENDPOINT).json()["results"][0]["zaeLayers"]
        status_by_name = {z["name"]: z["deployStatus"] for z in zae_layers}
        self.assertEqual(status_by_name["Deployed zone"], "DEPLOYED")
        self.assertEqual(status_by_name["Missing zone"], "NOT_DEPLOYED")

    def test_soft_deleted_zone_does_not_report_its_layer_as_deployed(self):
        # The import ignores soft-deleted zones, so the status must too — it is what the
        # UI offers "redeploy with override" from, and there is nothing left to override.
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "batch")
        _insert_zae("34", "zfee", "Deleted zone")
        _insert_zae("34", "zrf", "Live zone")

        polygon = self.create_polygon(
            [(3.8, 43.5), (3.9, 43.5), (3.9, 43.6), (3.8, 43.6), (3.8, 43.5)]
        )
        for layer_name, deleted in (("Deleted zone", True), ("Live zone", False)):
            zone = GeoCustomZone.objects.create(
                name=layer_name,
                import_layer_name=layer_name,
                deleted=deleted,
                geometry=polygon,
            )
            zone.geo_zones.add(self.department)

        self.authenticate_user(create_super_admin())
        zae_layers = self.client.get(ENDPOINT).json()["results"][0]["zaeLayers"]
        status_by_name = {z["name"]: z["deployStatus"] for z in zae_layers}
        self.assertEqual(status_by_name["Deleted zone"], "NOT_DEPLOYED")
        # control: an identical but live zone DOES report deployed, so the assertion
        # above is the deleted=False filter and not a mis-built fixture
        self.assertEqual(status_by_name["Live zone"], "DEPLOYED")

    def test_zone_deployed_in_another_department_does_not_count(self):
        # Layer names repeat across departments ("ZFEE"): an unscoped name match would
        # report Hérault's layer as deployed because Gard's is. The UI reads this status
        # to pre-tick (and require) the destructive override option.
        gard = create_gard_department(region=self.region)
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "batch")
        _insert_zae("34", "zfee", "ZFEE")

        zone = GeoCustomZone.objects.create(
            name="ZFEE",
            import_layer_name="ZFEE",
            geometry=self.create_polygon(
                [(4.3, 43.8), (4.4, 43.8), (4.4, 43.9), (4.3, 43.9), (4.3, 43.8)]
            ),
        )
        zone.geo_zones.add(gard)

        self.authenticate_user(create_super_admin())
        zae_layers = self.client.get(ENDPOINT).json()["results"][0]["zaeLayers"]
        status_by_name = {z["name"]: z["deployStatus"] for z in zae_layers}
        self.assertEqual(status_by_name["ZFEE"], "NOT_DEPLOYED")

    def test_malformed_filters_do_not_crash(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "batch")

        self.authenticate_user(create_super_admin())
        for bad_date in ("not-a-date", "2024-02-31"):  # regex miss AND calendar-invalid
            response = self.client.get(
                ENDPOINT,
                {"batchCreatedAtMin": bad_date, "limit": "-5", "offset": "-3"},
            )
            self.assertEqual(response.status_code, 200, bad_date)
            self.assertEqual(response.json()["count"], 1)  # bad date ignored


class DataDeploymentBatchesViewTests(BaseAPITestCase):
    """GET data-deployment/batches/ — flat listing of every batch, one row per batch
    (not per geozone), each carrying the geozone of its run."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def test_unauthenticated_returns_401(self):
        self.assertEqual(self.client.get(BATCHES_ENDPOINT).status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        self.assertEqual(self.client.get(BATCHES_ENDPOINT).status_code, 403)

    def test_lists_every_batch_flat_with_its_geozone(self):
        run_dept = _insert_run(self.department.id)
        _insert_batch(
            run_dept,
            "batch-herault",
            tiles_url="s3://aigle-tiles/aerial/languedoc/2024_herault",
        )
        run_commune = _insert_run(self.commune.id)
        _insert_batch(run_commune, "batch-montpellier")

        self.authenticate_user(create_super_admin())
        response = self.client.get(BATCHES_ENDPOINT)
        self.assertEqual(response.status_code, 200)

        data = response.json()
        self.assertEqual(data["count"], 2)  # one row per batch, not per geozone
        by_name = {b["name"]: b for b in data["results"]}
        herault = by_name["batch-herault"]
        self.assertEqual(herault["uuid"], str(herault["id"]))
        self.assertEqual(herault["runId"], run_dept)
        self.assertEqual(herault["geozoneId"], self.department.id)
        self.assertEqual(herault["geozoneName"], "Hérault")
        self.assertEqual(
            herault["tilesUrl"],
            "https://tiles.aigle.beta.gouv.fr/aerial/languedoc/2024_herault/{z}/{x}/{y}.webp",
        )
        self.assertEqual(herault["deployStatus"], "NOT_DEPLOYED")
        self.assertEqual(herault["year"], 2024)  # the imagery year of its run
        self.assertEqual(by_name["batch-montpellier"]["geozoneName"], "Montpellier")

    def test_batch_without_run_has_no_year(self):
        _insert_batch(None, "runless")

        self.authenticate_user(create_super_admin())
        (batch,) = self.client.get(BATCHES_ENDPOINT).json()["results"]
        self.assertIsNone(batch["runId"])
        self.assertIsNone(batch["year"])

    def test_q_filters_on_batch_name_only(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "pools-2024")
        # "caravans" appears only in the tiles url — the batch listing searches names
        _insert_batch(
            run_id, "other-2024", tiles_url="s3://aigle-tiles/aerial/caravans-2024"
        )

        self.authenticate_user(create_super_admin())
        data = self.client.get(BATCHES_ENDPOINT, {"q": "pools"}).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["name"], "pools-2024")

        self.assertEqual(
            self.client.get(BATCHES_ENDPOINT, {"q": "caravans"}).json()["count"], 0
        )

    def test_q_matches_ids_and_the_geozone_of_the_run(self):
        run_dept = _insert_run(self.department.id)
        batch_dept = _insert_batch(run_dept, "batch-a")
        run_commune = _insert_run(self.commune.id)
        _insert_batch(run_commune, "batch-b")
        _insert_batch(_insert_run(None), "orphan")

        self.authenticate_user(create_super_admin())

        def names(q):
            return {
                b["name"]
                for b in self.client.get(BATCHES_ENDPOINT, {"q": q}).json()["results"]
            }

        self.assertEqual(names("Montpellier"), {"batch-b"})
        self.assertEqual(names("herault"), {"batch-a", "batch-b"})  # department
        self.assertEqual(names("34"), {"batch-a", "batch-b"})  # department code
        self.assertEqual(names("34172"), {"batch-b"})  # commune code
        self.assertIn("batch-a", names(str(batch_dept)))
        self.assertIn("batch-b", names(str(run_commune)))

    def test_batch_without_geozone_is_listed_without_one(self):
        _insert_batch(_insert_run(None), "orphan-batch")

        self.authenticate_user(create_super_admin())
        data = self.client.get(BATCHES_ENDPOINT).json()
        self.assertEqual(data["count"], 1)
        self.assertIsNone(data["results"][0]["geozoneId"])
        self.assertIsNone(data["results"][0]["geozoneName"])

    def test_batch_with_unknown_geozone_is_listed_without_one(self):
        # run.geozone_id is env-specific: a copied schema can point at no geozone here
        _insert_batch(_insert_run(99999999), "dangling-batch")

        self.authenticate_user(create_super_admin())
        data = self.client.get(BATCHES_ENDPOINT).json()
        self.assertIsNone(data["results"][0]["geozoneId"])
        self.assertIsNone(data["results"][0]["geozoneName"])

    def test_deployment_statuses(self):
        run_id = _insert_run(self.department.id)
        _insert_batch(run_id, "not-deployed")
        running = _insert_batch(run_id, "running")
        deployed = _insert_batch(run_id, "deployed")
        create_detection(
            batch_id=str(running),
            tile_set=create_tile_set(name="ts-running", last_import_ended_at=None),
        )
        create_detection(
            batch_id=str(deployed),
            tile_set=create_tile_set(
                name="ts-deployed", last_import_ended_at=timezone.now()
            ),
        )

        self.authenticate_user(create_super_admin())
        status_by_name = {
            b["name"]: b["deployStatus"]
            for b in self.client.get(BATCHES_ENDPOINT).json()["results"]
        }
        self.assertEqual(status_by_name["not-deployed"], "NOT_DEPLOYED")
        self.assertEqual(status_by_name["running"], "DEPLOYMENT_RUNNING")
        self.assertEqual(status_by_name["deployed"], "DEPLOYED")

    def test_pagination(self):
        run_id = _insert_run(self.department.id)
        for index in range(3):
            _insert_batch(run_id, f"batch-{index}")

        self.authenticate_user(create_super_admin())
        data = self.client.get(BATCHES_ENDPOINT, {"limit": 2, "offset": 2}).json()
        self.assertEqual(data["count"], 3)  # count is the unpaginated total
        self.assertEqual(len(data["results"]), 1)


class DataDeploymentZaeViewTests(BaseAPITestCase):
    """GET data-deployment/zae/ — zae layers grouped by department, paginated over
    the departments."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        _provision_schema()

    def test_unauthenticated_returns_401(self):
        self.assertEqual(self.client.get(ZAE_ENDPOINT).status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        self.assertEqual(self.client.get(ZAE_ENDPOINT).status_code, 403)

    def test_groups_layers_by_department(self):
        _insert_zae("34", "zfee", "ZFEE Hérault")
        _insert_zae("34", "zrf", "ZRF Hérault")
        _insert_zae("30", "zi", "ZI Gard")

        self.authenticate_user(create_super_admin())
        response = self.client.get(ZAE_ENDPOINT)
        self.assertEqual(response.status_code, 200)

        data = response.json()
        self.assertEqual(data["count"], 2)  # one row per department
        by_code = {group["departmentCode"]: group for group in data["results"]}

        herault = by_code["34"]
        self.assertEqual(herault["uuid"], "34")
        self.assertEqual(herault["departmentName"], "Hérault")
        self.assertEqual(herault["geozoneId"], self.department.id)
        self.assertEqual(
            {z["name"] for z in herault["zaeLayers"]}, {"ZFEE Hérault", "ZRF Hérault"}
        )
        self.assertEqual(
            herault["zaeLayers"][0]["typeName"], "Zones à fort enjeu environnemental"
        )

        # the Gard department isn't in the app -> no geozone to deploy its layers onto
        self.assertIsNone(by_code["30"]["departmentName"])
        self.assertIsNone(by_code["30"]["geozoneId"])

    def test_q_filters_layers_and_the_departments_shown(self):
        _insert_zae("34", "zfee", "Cabanisation Hérault")
        _insert_zae("34", "zrf", "Autre zone")
        _insert_zae("30", "zi", "Zone Gard")

        self.authenticate_user(create_super_admin())
        data = self.client.get(ZAE_ENDPOINT, {"q": "cabanisation"}).json()
        self.assertEqual(data["count"], 1)
        group = data["results"][0]
        self.assertEqual(group["departmentCode"], "34")
        # only the matching layers are kept inside the group
        self.assertEqual(
            [z["name"] for z in group["zaeLayers"]], ["Cabanisation Hérault"]
        )

    def test_q_matching_the_department_keeps_all_its_layers(self):
        _insert_zae("34", "zfee", "Zone A")
        _insert_zae("34", "zrf", "Zone B")
        _insert_zae("30", "zi", "Zone Gard")

        self.authenticate_user(create_super_admin())
        for q in ("Hérault", "herault", "34"):
            data = self.client.get(ZAE_ENDPOINT, {"q": q}).json()
            self.assertEqual(data["count"], 1, q)
            self.assertEqual(len(data["results"][0]["zaeLayers"]), 2, q)

    def test_q_matches_layer_id_and_type_label(self):
        zae_id = _insert_zae("34", "zfee", "Zone A")
        _insert_zae("34", "zrf", "Zone B")
        _insert_zae("30", "zi", "Zone C")

        self.authenticate_user(create_super_admin())

        def names(q):
            return {
                z["name"]
                for group in self.client.get(ZAE_ENDPOINT, {"q": q}).json()["results"]
                for z in group["zaeLayers"]
            }

        self.assertIn("Zone A", names(str(zae_id)))
        self.assertEqual(names("inondables"), {"Zone C"})
        self.assertEqual(names("zrf"), {"Zone B"})

    def test_deployment_status(self):
        _insert_zae("34", "zfee", "Deployed zone")
        _insert_zae("34", "zrf", "Missing zone")
        zone = GeoCustomZone.objects.create(
            name="Renamed by an admin",
            import_layer_name="Deployed zone",
            geometry=self.create_polygon(
                [(3.8, 43.5), (3.9, 43.5), (3.9, 43.6), (3.8, 43.6), (3.8, 43.5)]
            ),
        )
        zone.geo_zones.add(self.department)

        self.authenticate_user(create_super_admin())
        layers = self.client.get(ZAE_ENDPOINT).json()["results"][0]["zaeLayers"]
        status_by_name = {z["name"]: z["deployStatus"] for z in layers}
        self.assertEqual(status_by_name["Deployed zone"], "DEPLOYED")
        self.assertEqual(status_by_name["Missing zone"], "NOT_DEPLOYED")

    def test_pagination_is_over_departments(self):
        for code in ("30", "34", "11"):
            _insert_zae(code, "zfee", f"Zone {code}")

        self.authenticate_user(create_super_admin())
        data = self.client.get(ZAE_ENDPOINT, {"limit": 2, "offset": 0}).json()
        self.assertEqual(data["count"], 3)
        self.assertEqual([g["departmentCode"] for g in data["results"]], ["11", "30"])


class DataDeploymentRunViewTests(BaseAPITestCase):
    """POST data-deployment/<geozone_id>/run/ — creates the per-batch TileSets and
    the Cabanisation UserGroup inline, then queues the import commands. The Celery
    dispatch (CommandAsyncService.run_command_async) is mocked so nothing is enqueued."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)  # insee_code 34
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def _create_cabanisation_category(self):
        return ObjectTypeCategory.objects.create(name="Cabanisation")

    def _url(self, geozone_id):
        return RUN_ENDPOINT.format(geozone_id=geozone_id)

    def test_run_unauthenticated_returns_401(self):
        response = self.client.post(self._url(self.department.id))
        self.assertEqual(response.status_code, 401)

    def test_run_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        response = self.client.post(self._url(self.department.id))
        self.assertEqual(response.status_code, 403)

    def test_run_department_creates_tilesets_usergroup_and_queues_commands(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(
            run_id,
            "batch-herault",
            tiles_url="s3://aigle-tiles/aerial/languedoc/2024_herault",
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.department.id))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["tileSetsCreated"], ["Hérault (34) 2024"])
        self.assertEqual(data["userGroupName"], "Cabanisation Hérault (34)")
        self.assertEqual(len(data["queuedCommands"]), 6)

        # TileSet: one per batch, BACKGROUND, xyz, dated to src_image_year, zoom 15-19,
        # born DEACTIVATED so users don't see it until its import finishes
        tile_set = TileSet.objects.get(name="Hérault (34) 2024")
        self.assertEqual(tile_set.tile_set_status, TileSetStatus.DEACTIVATED)
        self.assertEqual(tile_set.tile_set_type, TileSetType.BACKGROUND)
        self.assertEqual(tile_set.tile_set_scheme, TileSetScheme.xyz)
        self.assertEqual(tile_set.date, date(2024, 1, 1))
        self.assertEqual(tile_set.min_zoom, 15)
        self.assertEqual(tile_set.max_zoom, 19)
        self.assertEqual(
            tile_set.url,
            "https://tiles.aigle.beta.gouv.fr/aerial/languedoc/2024_herault/{z}/{x}/{y}.webp",
        )
        self.assertTrue(tile_set.geo_zones.filter(id=self.department.id).exists())

        # UserGroup: DDTM (department), scoped to the geozone + Cabanisation category
        user_group = UserGroup.objects.get(name="Cabanisation Hérault (34)")
        self.assertEqual(user_group.user_group_type, UserGroupType.DDTM)
        self.assertTrue(user_group.geo_zones.filter(id=self.department.id).exists())
        self.assertTrue(
            user_group.object_type_categories.filter(name="Cabanisation").exists()
        )

        # Commands queued in dependency order with the right parameters
        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        self.assertEqual(
            [name for name, _ in calls],
            [
                "import_custom_zones",
                "create_tile",
                "import_parcels",
                "import_detections",
                "compute_detection_type_overlaps",
                "import_sitadel",
            ],
        )
        params = dict(calls)
        self.assertEqual(params["import_custom_zones"], {"--department-code": "34"})
        self.assertEqual(
            params["create_tile"], {"--geozone-uuid": str(self.department.uuid)}
        )
        self.assertEqual(params["import_parcels"], {"--department-code": "34"})
        self.assertEqual(
            params["import_detections"],
            {
                "--tile-set-id": tile_set.id,
                "--batch-id": str(batch_id),
                # the tile set was created by this deploy, so its import reveals it
                "--activate-tile-set": True,
            },
        )
        self.assertEqual(
            params["compute_detection_type_overlaps"],
            {"--geozone-uuid": str(self.department.uuid)},
        )
        self.assertEqual(
            params["import_sitadel"],
            {"--department-code": "34", "--persist-data": True},
        )

    def test_run_reusing_an_existing_tileset_leaves_its_status_alone(self):
        """A re-deploy lands on the existing TileSet, which may have live users on it:
        its status must not change, so its import never gets --activate-tile-set."""
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(
            run_id, "batch-herault", tiles_url="s3://aigle-tiles/x/2024_herault"
        )
        existing = create_tile_set(
            name="Hérault (34) 2024", tile_set_status=TileSetStatus.HIDDEN
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.department.id))

        self.assertEqual(response.status_code, 200)
        existing.refresh_from_db()
        self.assertEqual(existing.tile_set_status, TileSetStatus.HIDDEN)

        params = dict(
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        )
        self.assertEqual(
            params["import_detections"],
            {"--tile-set-id": existing.id, "--batch-id": str(batch_id)},
        )

    def test_run_commune_uses_parent_department_and_collectivity_group(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.commune.id, src_image_year=2023)
        _insert_batch(
            run_id, "batch-mtp", tiles_url="s3://aigle-tiles/aerial/oc/2023_montpellier"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.commune.id))

        self.assertEqual(response.status_code, 200)
        # commune -> COLLECTIVITY group, tile set named after the commune
        user_group = UserGroup.objects.get(name="Cabanisation Montpellier (34172)")
        self.assertEqual(user_group.user_group_type, UserGroupType.COLLECTIVITY)
        self.assertTrue(
            TileSet.objects.filter(name="Montpellier (34172) 2023").exists()
        )

        # a DDTM-level group is ALSO created for the commune's parent department
        ddtm = UserGroup.objects.get(name="Cabanisation Hérault (34)")
        self.assertEqual(ddtm.user_group_type, UserGroupType.DDTM)
        self.assertTrue(ddtm.geo_zones.filter(id=self.department.id).exists())
        self.assertTrue(
            ddtm.object_type_categories.filter(name="Cabanisation").exists()
        )

        # department-scoped commands use the commune's PARENT department insee_code
        params = dict(
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        )
        self.assertEqual(params["import_custom_zones"], {"--department-code": "34"})
        self.assertEqual(params["import_parcels"], {"--department-code": "34"})

    def test_run_epci_scopes_tileset_and_group_to_the_epci_itself(self):
        # EPCI is a real collectivity level: deploying one scopes the TileSet and the
        # collectivity group to the EPCI zone. The permission layer reaches its communes
        # through DetectionObject.commune.epci, so membership stays live instead of being
        # frozen into a commune list at deployment time.
        self._create_cabanisation_category()
        beziers = create_beziers_commune(department=self.department)
        epci = create_montpellier_mediterranee_epci(
            department=self.department, communes=[self.commune, beziers]
        )
        run_id = _insert_run(epci.id, src_image_year=2024)
        _insert_batch(
            run_id, "batch-epci", tiles_url="s3://aigle-tiles/aerial/2024_epci"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self.client.post(self._url(epci.id))

        self.assertEqual(response.status_code, 200)

        tile_set = TileSet.objects.get(
            name="Montpellier Méditerranée Métropole (243400017) 2024"
        )
        self.assertEqual(
            set(tile_set.geo_zones.values_list("id", flat=True)), {epci.id}
        )

        group = UserGroup.objects.get(
            name="Cabanisation Montpellier Méditerranée Métropole (243400017)"
        )
        self.assertEqual(group.user_group_type, UserGroupType.COLLECTIVITY)
        self.assertEqual(set(group.geo_zones.values_list("id", flat=True)), {epci.id})

    def test_run_epci_links_custom_zones_of_its_collectivities_to_its_group(self):
        # zones à enjeux imported by an earlier deploy are attached to their DEPARTMENT,
        # while an EPCI group is scoped to its communes — the link must walk the
        # commune/department hierarchy, or the group ends up with no zone at all and its
        # users see an empty map.
        self._create_cabanisation_category()
        beziers = create_beziers_commune(department=self.department)
        epci = create_montpellier_mediterranee_epci(
            department=self.department, communes=[self.commune, beziers]
        )

        def _zone(name, color, geo_zone, status=GeoCustomZoneStatus.ACTIVE):
            zone = GeoCustomZone.objects.create(
                name=name, color=color, geo_custom_zone_status=status
            )
            zone.geo_zones.add(geo_zone)
            return zone

        department_zone = _zone("ZAE Hérault", "#123456", self.department)
        commune_zone = _zone("ZAE Béziers", "#234567", beziers)
        inactive_zone = _zone(
            "ZAE Hérault archivée",
            "#654321",
            self.department,
            status=GeoCustomZoneStatus.INACTIVE,
        )
        other_department_zone = _zone("ZAE Gard", "#abcdef", create_gard_department())

        run_id = _insert_run(epci.id, src_image_year=2024)
        _insert_batch(
            run_id, "batch-epci", tiles_url="s3://aigle-tiles/aerial/2024_epci"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self.client.post(self._url(epci.id))

        self.assertEqual(response.status_code, 200)
        group = UserGroup.objects.get(
            name="Cabanisation Montpellier Méditerranée Métropole (243400017)"
        )
        # the department's zone AND a single commune's zone, but not the inactive one
        # nor another department's
        self.assertEqual(
            set(group.geo_custom_zones.values_list("id", flat=True)),
            {department_zone.id, commune_zone.id},
        )
        self.assertNotIn(
            inactive_zone.id, group.geo_custom_zones.values_list("id", flat=True)
        )
        self.assertNotIn(
            other_department_zone.id,
            group.geo_custom_zones.values_list("id", flat=True),
        )
        # the department's DDTM group covers the whole department: its own zone + the
        # zones of any of its communes
        ddtm = UserGroup.objects.get(name="Cabanisation Hérault (34)")
        self.assertEqual(
            set(ddtm.geo_custom_zones.values_list("id", flat=True)),
            {department_zone.id, commune_zone.id},
        )

    def test_run_reuses_existing_department_ddtm_group(self):
        # a second deploy under the same department must reuse the one DDTM group
        self._create_cabanisation_category()
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            self.client.post(self._url(self.commune.id))
            self.client.post(self._url(self.commune.id))
        self.assertEqual(
            UserGroup.objects.filter(name="Cabanisation Hérault (34)").count(), 1
        )

    def test_run_missing_cabanisation_category_returns_400(self):
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2024_y")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(self.department.id))

        self.assertEqual(response.status_code, 400)
        self.assertIn("Cabanisation", response.json()["detail"])
        # the category is checked before any write/dispatch
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2024").exists())
        run_command.assert_not_called()

    def test_run_skips_batches_without_tiles_url_or_year(self):
        self._create_cabanisation_category()
        run_with_year = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_with_year, "ok", tiles_url="s3://aigle-tiles/x/2024_y")
        run_no_year = _insert_run(self.department.id, src_image_year=None)
        _insert_batch(run_no_year, "no-year", tiles_url="s3://aigle-tiles/x/none")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            data = self.client.post(self._url(self.department.id)).json()

        self.assertEqual(data["tileSetsCreated"], ["Hérault (34) 2024"])
        self.assertEqual({b["name"] for b in data["skippedBatches"]}, {"no-year"})

    def test_run_out_of_range_year_skips_batch_without_aborting(self):
        self._create_cabanisation_category()
        good = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(good, "ok", tiles_url="s3://aigle-tiles/x/2024_y")
        bad = _insert_run(self.department.id, src_image_year=99999)
        _insert_batch(bad, "bad-year", tiles_url="s3://aigle-tiles/x/bad")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            data = self.client.post(self._url(self.department.id)).json()

        # the implausible year is skipped, the valid batch still deploys
        self.assertEqual(data["tileSetsCreated"], ["Hérault (34) 2024"])
        self.assertEqual({b["name"] for b in data["skippedBatches"]}, {"bad-year"})

    def test_run_tileset_url_conflict_returns_400(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2024_y")
        # a different TileSet already owns the url this batch would generate
        create_tile_set(
            name="Conflicting",
            url="https://tiles.aigle.beta.gouv.fr/x/2024_y/{z}/{x}/{y}.webp",
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(self.department.id))

        # IntegrityError is translated to a clean 400, not a 500
        self.assertEqual(response.status_code, 400)
        self.assertIn("conflict", response.json()["detail"].lower())
        run_command.assert_not_called()
        # the atomic block rolled back: no UserGroup left behind
        self.assertFalse(
            UserGroup.objects.filter(name="Cabanisation Hérault (34)").exists()
        )

    def test_run_nonexistent_geozone_returns_400(self):
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(99999999))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_run_non_deployable_geozone_returns_400(self):
        # a region is a valid geozone but not a deployable type
        self._create_cabanisation_category()
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(self.region.id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not deployable", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_run_with_selected_batches_deploys_only_those(self):
        self._create_cabanisation_category()
        run_keep = _insert_run(self.department.id, src_image_year=2024)
        keep = _insert_batch(run_keep, "keep", tiles_url="s3://aigle-tiles/x/2024_keep")
        run_drop = _insert_run(self.department.id, src_image_year=2025)
        _insert_batch(run_drop, "drop", tiles_url="s3://aigle-tiles/x/2025_drop")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id), {"batchIds": [keep]}, format="json"
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        # only the selected batch's tile set is created
        self.assertEqual(data["tileSetsCreated"], ["Hérault (34) 2024"])
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2025").exists())

        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        detection_batch_ids = [
            params["--batch-id"]
            for name, params in calls
            if name == "import_detections"
        ]
        self.assertEqual(detection_batch_ids, [str(keep)])

    def test_run_with_empty_batch_selection_skips_tilesets_and_detections(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id), {"batchIds": []}, format="json"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tileSetsCreated"], [])
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2024").exists())
        names = [c.kwargs["command_name"] for c in run_command.call_args_list]
        self.assertNotIn("import_detections", names)
        # department-wide steps still run regardless of batch selection
        self.assertIn("create_tile", names)
        self.assertIn("import_parcels", names)
        self.assertIn("import_sitadel", names)

    def test_run_with_selected_zae_layers_imports_only_those_ids(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        keep = _insert_zae("34", "zfee", "Keep zone")
        _insert_zae("34", "zrf", "Drop zone")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id), {"zaeLayerIds": [keep]}, format="json"
            )

        self.assertEqual(response.status_code, 200)
        params = dict(
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        )
        # only the selected id is imported, via --ids (not the whole department)
        self.assertEqual(params["import_custom_zones"], {"--ids": [keep]})

    def test_run_with_override_passes_the_flag_to_import_custom_zones(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        keep = _insert_zae("34", "zfee", "Keep zone")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id),
                {"zaeLayerIds": [keep], "overrideCustomZones": True},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        params = dict(
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        )
        self.assertEqual(
            params["import_custom_zones"], {"--ids": [keep], "--override": True}
        )

    def test_run_without_override_omits_the_flag(self):
        # the flag must be absent, not False: it is what tells the command to replace
        # existing zones, and the admin UI only opts in explicitly
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        _insert_zae("34", "zfee", "A zone")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id),
                {"overrideCustomZones": False},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        params = dict(
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        )
        self.assertEqual(params["import_custom_zones"], {"--department-code": "34"})

    def test_run_with_override_and_empty_zae_selection_still_skips_the_import(self):
        # overriding must not resurrect a command the empty selection skipped
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        _insert_zae("34", "zfee", "A zone")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id),
                {"zaeLayerIds": [], "overrideCustomZones": True},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        names = [c.kwargs["command_name"] for c in run_command.call_args_list]
        self.assertNotIn("import_custom_zones", names)

    def test_run_with_empty_zae_selection_skips_import_custom_zones(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        _insert_zae("34", "zfee", "A zone")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id), {"zaeLayerIds": []}, format="json"
            )

        self.assertEqual(response.status_code, 200)
        names = [c.kwargs["command_name"] for c in run_command.call_args_list]
        self.assertNotIn("import_custom_zones", names)

    def test_run_ignores_zae_id_from_another_department(self):
        self._create_cabanisation_category()
        run_id = _insert_run(self.department.id, src_image_year=2024)
        _insert_batch(run_id, "b", tiles_url="s3://aigle-tiles/x/2024_b")
        foreign = _insert_zae("30", "zfee", "Gard zone")  # department 30, not 34

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id), {"zaeLayerIds": [foreign]}, format="json"
            )

        self.assertEqual(response.status_code, 200)
        names = [c.kwargs["command_name"] for c in run_command.call_args_list]
        # the foreign id is out of scope for department 34 -> nothing to import, skipped
        self.assertNotIn("import_custom_zones", names)

    def test_queued_command_flags_match_real_argparse_specs(self):
        """The flags we queue must actually exist on each command. parse_parameters does
        NOT reject unknown/typo'd non-required flags, so assert membership against the
        introspected argparse spec directly (the source of truth the run-command UI uses)."""
        expected_flags = {
            "import_custom_zones": {"--department-code", "--ids", "--override"},
            "create_tile": {"--geozone-uuid"},
            "import_parcels": {"--department-code"},
            "import_detections": {
                "--tile-set-id",
                "--batch-id",
                "--activate-tile-set",
            },
            "import_sitadel": {"--department-code", "--persist-data"},
            "compute_detection_type_overlaps": {"--geozone-uuid"},
        }
        for command, flags in expected_flags.items():
            known = set(COMMANDS_AND_PARAMETERS_MAP[command])
            self.assertTrue(flags <= known, f"{command} is missing {flags - known}")

        # the dry-run trap: persist-data must coerce to boolean True, not a truthy string
        parsed = parse_parameters(
            "import_sitadel", {"--department-code": "34", "--persist-data": True}
        )
        self.assertIs(parsed["--persist-data"], True)


class DataDeploymentBatchRunViewTests(BaseAPITestCase):
    """POST data-deployment/<geozone_id>/batch/<batch_id>/run/ — deploy a single new
    millesime onto an already-deployed geozone: create only the batch's TileSet and
    queue its import_detections (no user group, no department-wide imports)."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def _url(self, geozone_id, batch_id):
        return BATCH_RUN_ENDPOINT.format(geozone_id=geozone_id, batch_id=batch_id)

    def test_batch_run_unauthenticated_returns_401(self):
        response = self.client.post(self._url(self.department.id, 1))
        self.assertEqual(response.status_code, 401)

    def test_batch_run_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        response = self.client.post(self._url(self.department.id, 1))
        self.assertEqual(response.status_code, 403)

    def test_batch_run_creates_only_its_tileset_and_queues_detections(self):
        run_id = _insert_run(self.department.id, src_image_year=2025)
        batch_id = _insert_batch(
            run_id, "batch-2025", tiles_url="s3://aigle-tiles/aerial/2025_herault"
        )
        # a second batch on the same geozone must be untouched by a single-batch deploy
        _insert_batch(
            run_id, "batch-other", tiles_url="s3://aigle-tiles/aerial/2024_herault"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.department.id, batch_id))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["tileSetsCreated"], ["Hérault (34) 2025"])
        self.assertEqual(len(data["queuedCommands"]), 4)

        tile_set = TileSet.objects.get(name="Hérault (34) 2025")
        self.assertEqual(tile_set.tile_set_type, TileSetType.BACKGROUND)
        self.assertEqual(tile_set.date, date(2025, 1, 1))
        self.assertTrue(tile_set.geo_zones.filter(id=self.department.id).exists())
        # only the targeted batch's tile set was created
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2024").exists())
        # no user group is created/touched for a single-batch deploy
        self.assertFalse(UserGroup.objects.exists())

        # tiles (idempotent), then the batch's detections and the geozone's overlap
        # report, then a department-wide sitadel refresh (new permits)
        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        self.assertEqual(
            calls,
            [
                (
                    "create_tile",
                    {"--geozone-uuid": str(self.department.uuid)},
                ),
                (
                    "import_detections",
                    {
                        "--tile-set-id": tile_set.id,
                        "--batch-id": str(batch_id),
                        "--activate-tile-set": True,
                    },
                ),
                (
                    "compute_detection_type_overlaps",
                    {"--geozone-uuid": str(self.department.uuid)},
                ),
                (
                    "import_sitadel",
                    {"--department-code": "34", "--persist-data": True},
                ),
            ],
        )

    def test_batch_run_commune_names_tileset_after_commune(self):
        run_id = _insert_run(self.commune.id, src_image_year=2023)
        batch_id = _insert_batch(
            run_id, "batch-mtp", tiles_url="s3://aigle-tiles/aerial/2023_mtp"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            data = self.client.post(self._url(self.commune.id, batch_id)).json()
        self.assertEqual(data["tileSetsCreated"], ["Montpellier (34172) 2023"])

    def test_batch_run_batch_not_in_geozone_returns_400(self):
        run_id = _insert_run(self.commune.id, src_image_year=2024)
        batch_id = _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2024_y")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            # batch exists, but under the commune — not under the department in the URL
            response = self.client.post(self._url(self.department.id, batch_id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_batch_run_nonexistent_geozone_returns_400(self):
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(99999999, 1))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_batch_run_undeployable_batch_returns_400(self):
        run_id = _insert_run(self.department.id, src_image_year=None)  # no year
        batch_id = _insert_batch(run_id, "no-year", tiles_url="s3://aigle-tiles/x/none")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(self.department.id, batch_id))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            'Batch "no-year" cannot be deployed (missing imagery year)',
        )
        run_command.assert_not_called()
        self.assertFalse(TileSet.objects.exists())

    def test_batch_run_without_tiles_url_says_so(self):
        batch_id = _insert_batch(_insert_run(self.department.id), "no-tiles")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            # a year doesn't make up for the missing tiles
            response = self.client.post(
                self._url(self.department.id, batch_id), {"year": 2018}, format="json"
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            'Batch "no-tiles" cannot be deployed (missing tiles url)',
        )
        run_command.assert_not_called()

    def test_batch_run_given_year_deploys_a_batch_without_one(self):
        run_id = _insert_run(self.department.id, src_image_year=None)
        batch_id = _insert_batch(run_id, "no-year", tiles_url="s3://aigle-tiles/x/2018")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self.client.post(
                self._url(self.department.id, batch_id), {"year": 2018}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tileSetsCreated"], ["Hérault (34) 2018"])
        self.assertEqual(
            TileSet.objects.get(name="Hérault (34) 2018").date, date(2018, 1, 1)
        )

    def test_batch_run_given_year_replaces_the_run_year(self):
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2018")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self.client.post(
                self._url(self.department.id, batch_id), {"year": "2018"}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tileSetsCreated"], ["Hérault (34) 2018"])
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2024").exists())

    def test_batch_run_null_year_keeps_the_run_year(self):
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2024")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self.client.post(
                self._url(self.department.id, batch_id), {"year": None}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tileSetsCreated"], ["Hérault (34) 2024"])

    def test_batch_run_invalid_year_returns_400(self):
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(run_id, "batch", tiles_url="s3://aigle-tiles/x/2024")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            for year, detail in (
                ("2018a", "year must be an integer"),
                (2018.5, "year must be an integer"),
                (True, "year must be an integer"),
                (
                    1850,
                    'Batch "batch" cannot be deployed '
                    "(imagery year 1850 outside 1900-2100)",
                ),
            ):
                with self.subTest(year=year):
                    response = self.client.post(
                        self._url(self.department.id, batch_id),
                        {"year": year},
                        format="json",
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["detail"], detail)
        run_command.assert_not_called()
        self.assertFalse(TileSet.objects.exists())


class DataDeploymentBatchRunOnGeozoneViewTests(BaseAPITestCase):
    """POST data-deployment/batch/<batch_id>/run/ with `geozoneUuid` — deploy a single
    batch onto a collectivity picked by the admin, whatever the geozone of its run."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def _post(self, batch_id, geozone_uuid, **body):
        return self.client.post(
            BATCH_RUN_ON_GEOZONE_ENDPOINT.format(batch_id=batch_id),
            {"geozoneUuid": str(geozone_uuid), **body},
            format="json",
        )

    def test_unauthenticated_returns_401(self):
        self.assertEqual(self._post(1, self.commune.uuid).status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        self.assertEqual(self._post(1, self.commune.uuid).status_code, 403)

    def test_batch_without_geozone_deploys_onto_picked_geozone(self):
        run_id = _insert_run(None, src_image_year=2023)
        batch_id = _insert_batch(
            run_id, "orphan", tiles_url="s3://aigle-tiles/aerial/2023_mtp"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self._post(batch_id, self.commune.uuid)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["tileSetsCreated"], ["Montpellier (34172) 2023"]
        )
        tile_set = TileSet.objects.get(name="Montpellier (34172) 2023")
        self.assertEqual(
            list(tile_set.geo_zones.values_list("id", flat=True)), [self.commune.id]
        )

        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        self.assertEqual(
            calls,
            [
                ("create_tile", {"--geozone-uuid": str(self.commune.uuid)}),
                (
                    "import_detections",
                    {
                        "--tile-set-id": tile_set.id,
                        "--batch-id": str(batch_id),
                        "--activate-tile-set": True,
                    },
                ),
                (
                    "compute_detection_type_overlaps",
                    {"--geozone-uuid": str(self.commune.uuid)},
                ),
                ("import_sitadel", {"--department-code": "34", "--persist-data": True}),
            ],
        )

    def test_picked_geozone_overrides_the_run_geozone(self):
        run_id = _insert_run(self.department.id, src_image_year=2024)
        batch_id = _insert_batch(
            run_id, "herault", tiles_url="s3://aigle-tiles/aerial/2024_herault"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid"):
            response = self._post(batch_id, self.commune.uuid)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["tileSetsCreated"], ["Montpellier (34172) 2024"]
        )
        self.assertFalse(TileSet.objects.filter(name="Hérault (34) 2024").exists())

    def test_invalid_geozone_uuid_returns_400(self):
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(
                BATCH_RUN_ON_GEOZONE_ENDPOINT.format(batch_id=1), {}, format="json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self._post(1, "not-a-uuid").status_code, 400)
        run_command.assert_not_called()

    def test_nonexistent_geozone_returns_400(self):
        batch_id = _insert_batch(
            _insert_run(None), "orphan", tiles_url="s3://aigle-tiles/x/y"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self._post(batch_id, "00000000-0000-0000-0000-000000000000")
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_nonexistent_batch_returns_400(self):
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self._post(99999999, self.commune.uuid)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_region_is_not_deployable(self):
        batch_id = _insert_batch(
            _insert_run(None, src_image_year=2024),
            "orphan",
            tiles_url="s3://aigle-tiles/x/y",
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self._post(batch_id, self.region.uuid)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not deployable", response.json()["detail"])
        run_command.assert_not_called()
        self.assertFalse(TileSet.objects.exists())

    def test_batch_without_run_cannot_be_deployed(self):
        # no run: no source imagery year to date the TileSet with
        batch_id = _insert_batch(None, "runless", tiles_url="s3://aigle-tiles/x/y")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self._post(batch_id, self.commune.uuid)
        self.assertEqual(response.status_code, 400)
        self.assertIn("cannot be deployed", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_batch_without_run_deploys_with_the_given_year(self):
        batch_id = _insert_batch(
            None, "runless", tiles_url="s3://aigle-tiles/aerial/2018_pertuis"
        )

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self._post(batch_id, self.commune.uuid, year=2018)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["tileSetsCreated"], ["Montpellier (34172) 2018"]
        )
        tile_set = TileSet.objects.get(name="Montpellier (34172) 2018")
        self.assertEqual(tile_set.date, date(2018, 1, 1))
        self.assertEqual(
            tile_set.url,
            "https://tiles.aigle.beta.gouv.fr/aerial/2018_pertuis/{z}/{x}/{y}.webp",
        )
        self.assertEqual(len(run_command.call_args_list), 4)

    def test_invalid_year_returns_400(self):
        batch_id = _insert_batch(None, "runless", tiles_url="s3://aigle-tiles/x/y")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self._post(batch_id, self.commune.uuid, year="deux mille")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "year must be an integer")
        run_command.assert_not_called()
        self.assertFalse(TileSet.objects.exists())


class DataDeploymentZaeRunViewTests(BaseAPITestCase):
    """POST data-deployment/<geozone_id>/zae/<zae_id>/run/ — deploy a single zae layer
    by importing that source row as a GeoCustomZone (import_custom_zones --ids)."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)  # insee_code 34
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def _url(self, geozone_id, zae_id):
        return ZAE_RUN_ENDPOINT.format(geozone_id=geozone_id, zae_id=zae_id)

    def test_zae_run_unauthenticated_returns_401(self):
        response = self.client.post(self._url(self.department.id, 1))
        self.assertEqual(response.status_code, 401)

    def test_zae_run_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        response = self.client.post(self._url(self.department.id, 1))
        self.assertEqual(response.status_code, 403)

    def test_zae_run_queues_import_custom_zones_for_that_row(self):
        zae_id = _insert_zae("34", "zfee", "ZFEE Hérault")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.department.id, zae_id))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["zaeLayerName"], "ZFEE Hérault")
        self.assertEqual(len(data["queuedCommands"]), 2)

        # its zones à enjeux figures change: the geozone's overlap report is recomputed
        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        self.assertEqual(
            calls,
            [
                ("import_custom_zones", {"--ids": zae_id}),
                (
                    "compute_detection_type_overlaps",
                    {"--geozone-uuid": str(self.department.uuid)},
                ),
            ],
        )

    def test_zae_run_with_override_passes_the_flag(self):
        # the only way to redeploy an already-deployed layer: replace the custom zone
        # it produced instead of failing (or silently skipping) on it
        zae_id = _insert_zae("34", "zfee", "ZFEE Hérault")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id, zae_id),
                {"overrideCustomZones": True},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            run_command.call_args_list[0].kwargs["parameters"],
            {"--ids": zae_id, "--override": True},
        )

    def test_zae_run_without_override_omits_the_flag(self):
        zae_id = _insert_zae("34", "zfee", "ZFEE Hérault")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(
                self._url(self.department.id, zae_id),
                {"overrideCustomZones": False},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            run_command.call_args_list[0].kwargs["parameters"], {"--ids": zae_id}
        )

    def test_zae_run_via_commune_resolves_parent_department(self):
        # the zae belongs to the parent department; deploying through the commune works
        zae_id = _insert_zae("34", "zrf", "ZRF Hérault")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(self.commune.id, zae_id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            run_command.call_args_list[0].kwargs["parameters"], {"--ids": zae_id}
        )

    def test_zae_run_layer_in_other_department_returns_400(self):
        # a zae of department 30 is out of scope for the Hérault (34) geozone
        zae_id = _insert_zae("30", "zfee", "ZFEE Gard")

        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(self.department.id, zae_id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()

    def test_zae_run_nonexistent_geozone_returns_400(self):
        self.authenticate_user(create_super_admin())
        with patch(RUN_COMMAND_PATH) as run_command:
            response = self.client.post(self._url(99999999, 1))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", response.json()["detail"].lower())
        run_command.assert_not_called()


class DataDeploymentPlansViewTests(BaseAPITestCase):
    """GET data-deployment/plans/ — one row per detections.plan, with its runs, their
    batches and the zae layers of its department, resolved onto an app geozone."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)  # insee 34
        self.commune = create_montpellier_commune(department=self.department)
        _provision_schema()

    def test_unauthenticated_returns_401(self):
        self.assertEqual(self.client.get(PLANS_ENDPOINT).status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        self.assertEqual(self.client.get(PLANS_ENDPOINT).status_code, 403)

    def test_lists_plan_with_runs_batches_and_zae(self):
        plan_id = _insert_plan("34172")
        run_id = _insert_run(self.commune.id, plan_id=plan_id, run_name="mtp_2024")
        batch_id = _insert_batch(
            run_id, "batch-mtp", tiles_url="s3://aigle-tiles/aerial/2024_mtp"
        )
        _insert_batch(_insert_run(self.commune.id), "not-in-plan")
        zae_id = _insert_zae("34", "zfee", "ZFEE Hérault")

        self.authenticate_user(create_super_admin())
        response = self.client.get(PLANS_ENDPOINT)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 1)

        plan = data["results"][0]
        self.assertEqual(plan["uuid"], str(plan_id))
        self.assertEqual(plan["id"], plan_id)
        self.assertEqual(plan["geozoneCode"], "34172")
        self.assertEqual(plan["status"], "done")
        self.assertEqual(plan["mode"], "deploy")
        self.assertEqual(plan["type"], "detection")
        self.assertEqual(plan["geozoneId"], self.commune.id)
        self.assertEqual(plan["geozoneName"], "Montpellier")
        self.assertEqual(plan["geozoneType"], "COMMUNE")
        self.assertEqual(plan["departmentCode"], "34")
        self.assertEqual(plan["departmentName"], "Hérault")
        self.assertEqual(
            plan["runs"],
            [
                {
                    "id": run_id,
                    "name": "mtp_2024",
                    "type": "Detection",
                    "status": "done",
                    "year": 2024,
                    "createdAt": plan["runs"][0]["createdAt"],
                }
            ],
        )
        # only the batches of the plan's runs
        self.assertEqual([b["id"] for b in plan["batches"]], [batch_id])
        self.assertEqual([z["id"] for z in plan["zaeLayers"]], [zae_id])
        self.assertEqual(plan["deployStatus"], "NOT_DEPLOYED")

    def test_plan_without_runs_resolves_its_geozone_by_code(self):
        _insert_plan("34", plan_status="pending")
        _insert_plan("243400017")  # an EPCI code
        epci = create_montpellier_mediterranee_epci(department=self.department)

        self.authenticate_user(create_super_admin())
        by_code = {
            p["geozoneCode"]: p
            for p in self.client.get(PLANS_ENDPOINT).json()["results"]
        }
        self.assertEqual(by_code["34"]["geozoneId"], self.department.id)
        self.assertEqual(by_code["34"]["runs"], [])
        self.assertEqual(by_code["34"]["deployStatus"], "NO_BATCH")
        self.assertEqual(by_code["243400017"]["geozoneId"], epci.id)
        self.assertEqual(by_code["243400017"]["departmentCode"], "34")

    def test_plan_with_unknown_code_has_no_geozone(self):
        _insert_plan("360001")  # a detections-only zone (bassin versant)

        self.authenticate_user(create_super_admin())
        plan = self.client.get(PLANS_ENDPOINT).json()["results"][0]
        self.assertIsNone(plan["geozoneId"])
        self.assertIsNone(plan["geozoneName"])
        self.assertEqual(plan["zaeLayers"], [])

    def test_deploy_status_aggregates_the_batches(self):
        plan_id = _insert_plan("34172")
        run_id = _insert_run(self.commune.id, plan_id=plan_id)
        _insert_batch(run_id, "not-deployed")
        deployed = _insert_batch(run_id, "deployed")
        create_detection(
            batch_id=str(deployed),
            tile_set=create_tile_set(
                name="ts-deployed", last_import_ended_at=timezone.now()
            ),
        )

        self.authenticate_user(create_super_admin())
        plan = self.client.get(PLANS_ENDPOINT).json()["results"][0]
        self.assertEqual(plan["deployStatus"], "PARTIALLY_DEPLOYED")

    def test_q_search(self):
        create_gard_department(region=self.region)
        mtp_plan = _insert_plan("34172")
        mtp_run = _insert_run(self.commune.id, plan_id=mtp_plan, run_name="mtp_run")
        mtp_batch = _insert_batch(mtp_run, "mtp-batch")
        gard_plan = _insert_plan("30", plan_type="segmentation")
        bassin_plan = _insert_plan("360001")

        self.authenticate_user(create_super_admin())

        def plan_ids(q):
            return {
                p["id"]
                for p in self.client.get(PLANS_ENDPOINT, {"q": q}).json()["results"]
            }

        self.assertEqual(plan_ids("Montpellier"), {mtp_plan})
        self.assertEqual(plan_ids("herault"), {mtp_plan})  # department name
        self.assertEqual(plan_ids("gard"), {gard_plan})  # resolved by code, no run
        self.assertEqual(plan_ids("34172"), {mtp_plan})
        self.assertEqual(plan_ids("3600"), {bassin_plan})  # code prefix
        self.assertEqual(plan_ids("segmentation"), {gard_plan})
        self.assertEqual(plan_ids("mtp_run"), {mtp_plan})
        self.assertEqual(plan_ids("mtp-batch"), {mtp_plan})
        self.assertIn(mtp_plan, plan_ids(str(mtp_plan)))
        self.assertIn(mtp_plan, plan_ids(str(mtp_run)))
        self.assertIn(mtp_plan, plan_ids(str(mtp_batch)))
        self.assertEqual(plan_ids("nothing-matches"), set())
        self.assertEqual(len(plan_ids("")), 3)

    def test_pagination(self):
        for code in ("34", "30", "11"):
            _insert_plan(code)

        self.authenticate_user(create_super_admin())
        data = self.client.get(PLANS_ENDPOINT, {"limit": 2, "offset": 2}).json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(len(data["results"]), 1)


class DataDeploymentPlanRunViewTests(BaseAPITestCase):
    """POST data-deployment/plan/<plan_id>/run/ — deploys the plan's batches onto its
    geozone, like the geozone deploy."""

    def setUp(self):
        super().setUp()
        self.region = create_occitanie_region()
        self.department = create_herault_department(region=self.region)
        self.commune = create_montpellier_commune(department=self.department)
        ObjectTypeCategory.objects.create(name="Cabanisation")
        _provision_schema()

    def _url(self, plan_id):
        return PLAN_RUN_ENDPOINT.format(plan_id=plan_id)

    def _post(self, plan_id, body=None):
        with patch(RUN_COMMAND_PATH, return_value="task-uuid") as run_command:
            response = self.client.post(self._url(plan_id), body or {}, format="json")
        calls = [
            (c.kwargs["command_name"], c.kwargs["parameters"])
            for c in run_command.call_args_list
        ]
        return response, calls

    def test_unauthenticated_returns_401(self):
        self.assertEqual(self.client.post(self._url(1)).status_code, 401)

    def test_regular_user_returns_403(self):
        self.authenticate_user(create_regular_user())
        self.assertEqual(self.client.post(self._url(1)).status_code, 403)

    def test_deploys_only_the_plan_batches_onto_its_geozone(self):
        plan_id = _insert_plan("34172")
        run_id = _insert_run(self.commune.id, plan_id=plan_id, src_image_year=2024)
        batch_id = _insert_batch(run_id, "plan", tiles_url="s3://aigle-tiles/x/2024")
        other_run = _insert_run(self.commune.id, src_image_year=2023)
        _insert_batch(other_run, "other", tiles_url="s3://aigle-tiles/x/2023")
        _insert_zae("34", "zfee", "ZFEE")

        self.authenticate_user(create_super_admin())
        response, calls = self._post(plan_id)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["planId"], plan_id)
        self.assertEqual(data["geozoneName"], "Montpellier")
        self.assertEqual(data["tileSetsCreated"], ["Montpellier (34172) 2024"])
        self.assertEqual(data["userGroupName"], "Cabanisation Montpellier (34172)")
        self.assertEqual(
            [name for name, _ in calls],
            [
                "import_custom_zones",
                "create_tile",
                "import_parcels",
                "import_detections",
                "compute_detection_type_overlaps",
                "import_sitadel",
            ],
        )
        self.assertEqual(dict(calls)["import_detections"]["--batch-id"], str(batch_id))
        self.assertEqual(
            dict(calls)["compute_detection_type_overlaps"],
            {"--geozone-uuid": str(self.commune.uuid)},
        )

    def test_batch_and_zae_selection(self):
        plan_id = _insert_plan("34172")
        run_a = _insert_run(self.commune.id, plan_id=plan_id, src_image_year=2023)
        _insert_batch(run_a, "a", tiles_url="s3://aigle-tiles/x/2023")
        run_b = _insert_run(self.commune.id, plan_id=plan_id, src_image_year=2024)
        keep = _insert_batch(run_b, "b", tiles_url="s3://aigle-tiles/x/2024")
        outsider = _insert_batch(
            _insert_run(self.commune.id, src_image_year=2022),
            "outsider",
            tiles_url="s3://aigle-tiles/x/2022",
        )
        zae_id = _insert_zae("34", "zfee", "ZFEE")

        self.authenticate_user(create_super_admin())
        response, calls = self._post(
            plan_id,
            {
                "batchIds": [keep, outsider],  # outsider isn't the plan's: ignored
                "zaeLayerIds": [zae_id],
                "overrideCustomZones": True,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [p["--batch-id"] for name, p in calls if name == "import_detections"],
            [str(keep)],
        )
        self.assertEqual(
            dict(calls)["import_custom_zones"], {"--ids": [zae_id], "--override": True}
        )

    def test_plan_resolved_by_code_deploys_onto_that_geozone(self):
        plan_id = _insert_plan("34")

        self.authenticate_user(create_super_admin())
        response, _ = self._post(plan_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["geozoneName"], "Hérault")
        self.assertEqual(response.json()["tileSetsCreated"], [])

    def test_nonexistent_plan_returns_400(self):
        self.authenticate_user(create_super_admin())
        response, calls = self._post(999999)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(calls, [])

    def test_plan_without_geozone_returns_400(self):
        plan_id = _insert_plan("360001")

        self.authenticate_user(create_super_admin())
        response, calls = self._post(plan_id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("360001", response.json()["detail"])
        self.assertEqual(calls, [])
