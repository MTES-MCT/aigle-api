import datetime
import uuid
from unittest import mock

from django.contrib.gis.geos import Polygon
from django.urls import reverse
from rest_framework import status

from core.models.geo_custom_zone import GeoCustomZone, GeoCustomZoneStatus
from core.models.tile_set import TileSetStatus
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.detection_data import (
    create_detection,
    create_detection_object,
    create_object_type,
    create_tile_set,
)
from core.tests.fixtures.geo_data import (
    create_complete_geo_hierarchy,
    create_montpellier_mediterranee_epci,
)
from core.tests.fixtures.users import (
    add_user_to_group,
    create_admin,
    create_regular_user,
    create_super_admin,
    create_user_group,
)


class GeoCommuneViewSetTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.geo_data = create_complete_geo_hierarchy()
        self.montpellier = self.geo_data["communes"]["montpellier"]
        self.herault = self.geo_data["departments"]["herault"]

        self.user = create_super_admin(email="testgeo@example.com")
        self.authenticate_user(self.user)

    def test_list_communes_authenticated(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response.data, list)
        self.assertGreaterEqual(len(response.data), 8)

    def test_list_communes_unauthenticated(self):
        self.unauthenticate()
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_retrieve_commune_detail(self):
        url = reverse(
            "GeoCommuneViewSet-detail", kwargs={"uuid": str(self.montpellier.uuid)}
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Montpellier")
        self.assertEqual(response.data["code"], "34172")

    def test_search_commune_by_exact_name(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "Montpellier"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        commune_names = [r["name"] for r in response.data]
        self.assertIn("Montpellier", commune_names)

    def test_search_commune_by_partial_name(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "Montpe"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        commune_names = [r["name"] for r in response.data]
        self.assertIn("Montpellier", commune_names)

    def test_search_commune_by_iso_code(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "34172"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data), 0)
        self.assertEqual(response.data[0]["code"], "34172")

    def test_search_commune_case_insensitive(self):
        url = reverse("GeoCommuneViewSet-list")
        response_lower = self.client.get(url, {"q": "montpellier"})
        response_upper = self.client.get(url, {"q": "MONTPELLIER"})

        self.assertEqual(response_lower.status_code, status.HTTP_200_OK)
        self.assertEqual(response_upper.status_code, status.HTTP_200_OK)

        results_lower = [r["name"] for r in response_lower.data]
        results_upper = [r["name"] for r in response_upper.data]

        self.assertIn("Montpellier", results_lower)
        self.assertIn("Montpellier", results_upper)

    def test_communes_ordered_by_iso_code(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        iso_codes = [r["code"] for r in response.data]
        self.assertEqual(iso_codes, sorted(iso_codes))

    def test_retrieve_nonexistent_commune_returns_404(self):
        fake_uuid = uuid.uuid4()
        url = reverse("GeoCommuneViewSet-detail", kwargs={"uuid": str(fake_uuid)})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_communes_returns_list(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response.data, list)

    def test_search_returns_best_match_first(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "Paris"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data), 0)
        self.assertTrue(response.data[0]["name"].startswith("Paris"))

    def test_search_across_regions(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "Boulogne"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data), 0)
        commune_names = [r["name"] for r in response.data]
        self.assertIn("Boulogne-Billancourt", commune_names)

    def test_search_several_comma_separated_terms(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"q": "34172, 30189,beziers,"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # sorted by code
        self.assertEqual(
            [r["code"] for r in response.data], ["30189", "34032", "34172"]
        )

    def test_search_several_terms_on_departments(self):
        url = reverse("GeoDepartmentViewSet-list")
        response = self.client.get(url, {"q": "34,30"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["code"] for r in response.data], ["30", "34"])

    def test_codes_filter_returns_exact_matches(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"codes": "34172,34032"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({r["code"] for r in response.data}, {"34172", "34032"})

    def test_codes_filter_ignores_unknown_codes(self):
        # Unknown codes are simply absent from the result; the caller computes rejects.
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"codes": "34172, 00000 ,34032"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({r["code"] for r in response.data}, {"34172", "34032"})

    def test_codes_filter_empty_returns_nothing(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"codes": " , "})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_uuids_filter_resolves_entities_with_their_codes(self):
        # Backs raw mode: uuids in -> entities (so the caller can read their codes).
        beziers = self.geo_data["communes"]["beziers"]
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(
            url, {"uuids": f"{self.montpellier.uuid},{beziers.uuid}"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {r["uuid"] for r in response.data},
            {str(self.montpellier.uuid), str(beziers.uuid)},
        )
        self.assertEqual({r["code"] for r in response.data}, {"34172", "34032"})

    def test_uuids_filter_invalid_uuid_returns_400(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"uuids": "not-a-uuid"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_regions_uuids_filter_keeps_only_that_region_communes(self):
        occitanie = self.geo_data["regions"]["occitanie"]
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"regionsUuids": str(occitanie.uuid)})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {r["code"] for r in response.data}, {"34172", "34032", "30189", "30007"}
        )

    def test_departments_uuids_filter_keeps_only_that_department_communes(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"departmentsUuids": str(self.herault.uuid)})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({r["code"] for r in response.data}, {"34172", "34032"})

    def test_epcis_uuids_filter_keeps_only_that_epci_communes(self):
        epci = create_montpellier_mediterranee_epci(
            department=self.herault,
            communes=[self.montpellier],
        )
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"epcisUuids": str(epci.uuid)})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({r["code"] for r in response.data}, {"34172"})

    def test_point_filter_returns_the_commune_holding_it(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"lng": 3.88, "lat": 43.61})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["code"] for r in response.data], ["34172"])

    def test_point_filter_outside_every_commune_returns_nothing(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"lng": -30, "lat": 40})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_point_filter_needs_both_coordinates(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"lng": 3.88})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data), 8)

    def test_point_filter_invalid_coordinate_returns_400(self):
        url = reverse("GeoCommuneViewSet-list")
        response = self.client.get(url, {"lng": "abc", "lat": 43.61})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_point_filter_stays_in_the_user_scope(self):
        user = create_regular_user(email="scoped@example.com")
        add_user_to_group(user, create_user_group(geo_zones=[self.montpellier]))
        self.authenticate_user(user)
        url = reverse("GeoCommuneViewSet-list")

        response = self.client.get(url, {"lng": 3.88, "lat": 43.61})
        self.assertEqual([r["code"] for r in response.data], ["34172"])

        # Nîmes, outside the user's territory
        nimes = self.geo_data["communes"]["nimes"]
        centroid = nimes.geometry.centroid
        response = self.client.get(url, {"lng": centroid.x, "lat": centroid.y})
        self.assertEqual(response.data, [])


SIZE = 0.001


def square(x):
    return Polygon.from_bbox((x, 43.5, x + SIZE, 43.5 + SIZE))


class TypeChangeScenarioTestCase(BaseAPITestCase):
    """Montpellier holds detections of 2024 in zones à enjeux, two of which overlap another
    type of 2024, one of the two being prescribable; Béziers is covered without
    detection; Nîmes has no tile set. Shared with the stored rates of the EPCIs and
    departments."""

    def setUp(self):
        super().setUp()
        self.geo_data = create_complete_geo_hierarchy()
        self.montpellier = self.geo_data["communes"]["montpellier"]
        self.beziers = self.geo_data["communes"]["beziers"]
        self.nimes = self.geo_data["communes"]["nimes"]
        self.herault = self.geo_data["departments"]["herault"]

        self.hard = create_object_type(
            name="Construction en dur", prescription_duration_years=10
        )
        self.pool = create_object_type(name="Piscine", prescription_duration_years=10)
        self.mobile_home = create_object_type(name="Mobil-home")
        self.caravan = create_object_type(name="Caravane")

        self.old = self._tile_set("2018", datetime.date(2018, 6, 1))
        self.latest = self._tile_set("2024", datetime.date(2024, 6, 1))
        # no detection ran on it yet
        self._tile_set("2025", datetime.date(2025, 6, 1))
        self.deactivated = self._tile_set(
            "2026 deactivated",
            datetime.date(2026, 6, 1),
            tile_set_status=TileSetStatus.DEACTIVATED,
        )

        self.active_zone = GeoCustomZone.objects.create(
            name="ZAE", geo_custom_zone_status=GeoCustomZoneStatus.ACTIVE
        )
        self.inactive_zone = GeoCustomZone.objects.create(
            name="ZAE off", geo_custom_zone_status=GeoCustomZoneStatus.INACTIVE
        )

        self.url = reverse("GeoCommuneViewSet-type-change-rates")
        self.authenticate_user(create_super_admin(email="rates@example.com"))

    def _tile_set(self, name, date, **kwargs):
        tile_set = create_tile_set(name=name, date=date, **kwargs)
        tile_set.geo_zones.add(self.herault)
        return tile_set

    def _detection(self, object_type, x, tile_set=None, custom_zone=None):
        detection_object = create_detection_object(
            object_type=object_type, commune=self.montpellier
        )
        if custom_zone:
            detection_object.geo_custom_zones.add(custom_zone)
        return create_detection(
            detection_object=detection_object,
            tile_set=tile_set or self.latest,
            geometry=square(x),
        )

    def _create_scenario(self):
        # the « En zone à enjeux » / « dont l'un est prescriptible » cell of the report
        # another type of the same year (80 % overlap), the prescribable one in the zone:
        # counted
        self._detection(self.pool, 3.5, custom_zone=self.active_zone)
        self._detection(self.mobile_home, 3.5002)
        # the prescribable one outside the zone: counted
        self._detection(self.mobile_home, 3.51, custom_zone=self.active_zone)
        self._detection(self.hard, 3.51)
        # the same type
        self._detection(self.pool, 3.52, custom_zone=self.active_zone)
        self._detection(self.pool, 3.52)
        # another type, but an older year
        self._detection(self.hard, 3.53, custom_zone=self.active_zone)
        self._detection(self.mobile_home, 3.53, tile_set=self.old)
        # another type, 20 % overlap: under the threshold
        self._detection(self.hard, 3.54, custom_zone=self.active_zone)
        self._detection(self.mobile_home, 3.5408)
        # neither is prescribable
        self._detection(self.mobile_home, 3.55, custom_zone=self.active_zone)
        self._detection(self.caravan, 3.55)
        # outside any zone à enjeux, then in a deactivated one
        self._detection(self.pool, 3.56)
        self._detection(self.mobile_home, 3.56)
        self._detection(self.pool, 3.57, custom_zone=self.inactive_zone)
        self._detection(self.mobile_home, 3.57)
        # on a deactivated tile set, newer than the latest year
        self._detection(
            self.pool, 3.58, tile_set=self.deactivated, custom_zone=self.active_zone
        )
        self._detection(self.mobile_home, 3.58, tile_set=self.deactivated)

    def _rates(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()


class GeoCommuneTypeChangeRatesTests(TypeChangeScenarioTestCase):
    def test_counts_per_commune(self):
        self._create_scenario()

        data = self._rates(q="34172,34032,30189")

        self.assertEqual(data["communesCount"], 3)
        communes = {commune["uuid"]: commune for commune in data["communes"]}
        self.assertEqual(
            communes[str(self.montpellier.uuid)],
            {
                "uuid": str(self.montpellier.uuid),
                "year": 2024,
                "detectionsCount": 6,
                "typeChangingCount": 2,
            },
        )
        # covered by the Hérault tile sets, without detection
        self.assertEqual(communes[str(self.beziers.uuid)]["year"], 2024)
        self.assertEqual(communes[str(self.beziers.uuid)]["detectionsCount"], 0)
        # no tile set
        self.assertIsNone(communes[str(self.nimes.uuid)]["year"])
        self.assertEqual(communes[str(self.nimes.uuid)]["detectionsCount"], 0)

    def test_follows_the_list_filters(self):
        self._create_scenario()

        data = self._rates(departmentsUuids=str(self.herault.uuid))

        self.assertEqual(
            {commune["uuid"] for commune in data["communes"]},
            {str(self.montpellier.uuid), str(self.beziers.uuid)},
        )

    def test_no_rates_above_the_maximum(self):
        with mock.patch("core.views.geo_commune.TYPE_CHANGE_RATES_MAX_COMMUNES", 1):
            data = self._rates(q="34172,34032")

        self.assertEqual(data["communesCount"], 2)
        self.assertEqual(data["maxCommunes"], 1)
        self.assertIsNone(data["communes"])

    def test_admin_forbidden(self):
        self.authenticate_user(create_admin(email="rates-admin@example.com"))
        response = self.client.get(self.url, {"q": "34172"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_regular_user_forbidden(self):
        self.authenticate_user(create_regular_user(email="rates-user@example.com"))
        response = self.client.get(self.url, {"q": "34172"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unauthenticated(self):
        self.unauthenticate()
        response = self.client.get(self.url, {"q": "34172"})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
