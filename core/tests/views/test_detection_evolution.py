"""`evolutions` on the map (KNOWN / NEW / DISAPPEARED between the last two millésimes of
a commune) and the `evolution` of an object's sheet."""

from datetime import date

from core.models.tile_set import TileSetType
from core.tests.fixtures.control_plan import ControlPlanTestCase
from core.tests.fixtures.detection_data import create_tile_set

MAP_URL = "/api/detection/"


class DetectionEvolutionTestCase(ControlPlanTestCase):
    def setUp(self):
        super().setUp()
        # the map clips to the zones' geometry, and the Hérault of the fixtures stops
        # west of Montpellier
        self.group.geo_zones.add(self.montpellier)

        self.ts_2018 = create_tile_set(name="Hérault 2018", date=date(2018, 6, 1))
        self.ts_2018.geo_zones.add(self.herault)
        # the sheet's previews are the tile sets whose zones' geometry meets the object
        for tile_set in (self.ts_2018, self.ts_2021, self.ts_2024):
            tile_set.geo_zones.add(self.montpellier)

        _, (_, self.known) = self.make_object(
            self.make_parcel(),
            detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
        )
        _, (self.new,) = self.make_object(self.make_parcel())
        self.disappeared_object, (_, self.disappeared) = self.make_object(
            self.make_parcel(),
            detections=[{"tile_set": self.ts_2018}, {"tile_set": self.ts_2021}],
        )
        # gone since 2021 already: older than the comparison
        _, (self.long_gone,) = self.make_object(
            self.make_parcel(), detections=[{"tile_set": self.ts_2018}]
        )

        self.params = {
            "customZonesUuids": f"{self.zone_a.uuid},{self.zone_b.uuid}",
            "objectTypesUuids": f"{self.cabane.uuid},{self.piscine.uuid}",
            "interfaceDrawn": "ALL",
        }
        self.authenticate_user(self.writer)

    def _features(self, **params):
        """The map's GeoJSON, by detection uuid: the properties of each feature."""
        response = self.client.get(
            MAP_URL, {**self.params, "geoFeature": "true", **params}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {
            feature["properties"]["uuid"]: feature["properties"]
            for feature in response.json()["features"]
        }

    def _uuids(self, *detections):
        return {str(detection.uuid) for detection in detections}


class MapEvolutionFilterTests(DetectionEvolutionTestCase):
    def test_by_default_the_latest_millesime_only(self):
        self.assertEqual(set(self._features()), self._uuids(self.known, self.new))
        self.assertEqual(
            set(self._features(evolutions="KNOWN,NEW")),
            self._uuids(self.known, self.new),
        )

    def test_new_objects(self):
        self.assertEqual(set(self._features(evolutions="NEW")), self._uuids(self.new))

    def test_known_objects(self):
        self.assertEqual(
            set(self._features(evolutions="KNOWN")), self._uuids(self.known)
        )

    def test_disappeared_objects_drawn_from_the_previous_millesime(self):
        features = self._features(evolutions="DISAPPEARED")

        self.assertEqual(set(features), self._uuids(self.disappeared))
        self.assertTrue(features[str(self.disappeared.uuid)]["disappeared"])

    def test_all_three_together(self):
        features = self._features(evolutions="KNOWN,NEW,DISAPPEARED")

        self.assertEqual(
            set(features), self._uuids(self.known, self.new, self.disappeared)
        )
        self.assertEqual(
            {uuid for uuid, row in features.items() if row["disappeared"]},
            self._uuids(self.disappeared),
        )

    def test_imagery_never_analysed_is_no_millesime(self):
        # between 2021 and 2024, but the detection never ran on it
        create_tile_set(name="Hérault 2023", date=date(2023, 6, 1)).geo_zones.add(
            self.herault
        )

        self.assertEqual(
            set(self._features(evolutions="DISAPPEARED")),
            self._uuids(self.disappeared),
        )

    def test_an_object_seen_on_a_later_partial_tile_set_has_not_disappeared(self):
        partial = create_tile_set(
            name="Hérault partiel 2022",
            date=date(2022, 6, 1),
            tile_set_type=TileSetType.PARTIAL,
        )
        partial.geo_zones.add(self.herault)
        self.make_object(
            self.make_parcel(),
            detections=[{"tile_set": self.ts_2021}, {"tile_set": partial}],
        )

        self.assertEqual(
            set(self._features(evolutions="DISAPPEARED")),
            self._uuids(self.disappeared),
        )

    def test_an_object_back_on_the_latest_millesime_is_not_new(self):
        _, (_, back) = self.make_object(
            self.make_parcel(),
            detections=[{"tile_set": self.ts_2018}, {"tile_set": self.ts_2024}],
        )

        self.assertEqual(set(self._features(evolutions="NEW")), self._uuids(self.new))
        self.assertIn(str(back.uuid), self._features(evolutions="KNOWN"))

    def test_the_other_filters_still_apply(self):
        self.assertEqual(
            self._features(
                evolutions="DISAPPEARED", objectTypesUuids=str(self.piscine.uuid)
            ),
            {},
        )

    def test_an_unknown_evolution_is_refused(self):
        response = self.client.get(MAP_URL, {**self.params, "evolutions": "GONE"})

        self.assertEqual(response.status_code, 400)


class ObjectEvolutionTests(DetectionEvolutionTestCase):
    def _sheet(self, detection):
        response = self.client.get(
            f"/api/detection-object/{detection.detection_object.uuid}/"
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_a_new_object(self):
        self.assertEqual(
            self._sheet(self.new)["evolution"],
            {
                "status": "NEW",
                "latestMillesimeDate": "2024-06-01",
                "previousMillesimeDate": "2021-06-01",
            },
        )

    def test_a_known_object(self):
        self.assertEqual(self._sheet(self.known)["evolution"]["status"], "KNOWN")

    def test_a_disappeared_object_opens_on_its_last_detection(self):
        sheet = self._sheet(self.disappeared)

        self.assertEqual(sheet["evolution"]["status"], "DISAPPEARED")
        self.assertEqual(sheet["detections"][0]["uuid"], str(self.disappeared.uuid))

    def test_even_when_its_millesime_is_not_among_the_usual_previews(self):
        # latest, six years before and the next most recent are previewed: 2024, 2018, 2023
        partial = create_tile_set(
            name="Hérault partiel 2023",
            date=date(2023, 6, 1),
            tile_set_type=TileSetType.PARTIAL,
        )
        partial.geo_zones.add(self.herault, self.montpellier)

        sheet = self._sheet(self.disappeared)

        self.assertEqual(sheet["detections"][0]["uuid"], str(self.disappeared.uuid))

    def test_each_object_of_a_detail_list(self):
        response = self.client.get(
            "/api/detection-object/",
            {
                "detectionUuids": ",".join(
                    str(detection.uuid)
                    for detection in (self.known, self.new, self.disappeared)
                ),
                "detail": "true",
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()
        rows = rows["results"] if isinstance(rows, dict) else rows
        self.assertEqual(
            {row["uuid"]: row["evolution"]["status"] for row in rows},
            {
                str(self.known.detection_object.uuid): "KNOWN",
                str(self.new.detection_object.uuid): "NEW",
                str(self.disappeared.detection_object.uuid): "DISAPPEARED",
            },
        )

    def test_nothing_for_an_object_gone_before_the_comparison(self):
        self.assertIsNone(self._sheet(self.long_gone)["evolution"])

    def test_nothing_where_a_single_millesime_was_analysed(self):
        for tile_set in (self.ts_2018, self.ts_2021):
            tile_set.detections.all().delete()

        self.assertIsNone(self._sheet(self.new)["evolution"])
