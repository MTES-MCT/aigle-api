from django.core.management import call_command
from django.urls import reverse
from rest_framework import status

from core.models.geo_commune_type_change import GeoCommuneTypeChange
from core.tests.fixtures.geo_data import create_montpellier_mediterranee_epci
from core.tests.fixtures.users import create_admin
from core.tests.views.test_geo_commune import TypeChangeScenarioTestCase


class StoredTypeChangeRatesTests(TypeChangeScenarioTestCase):
    """The « fausses superpositions » of the EPCI and department lists: what
    compute_detection_type_overlaps stored for their communes, added up."""

    def setUp(self):
        super().setUp()
        self.epci = create_montpellier_mediterranee_epci(
            department=self.herault, communes=[self.montpellier]
        )
        self.department_url = reverse("GeoDepartmentViewSet-type-change-rates")
        self.epci_url = reverse("GeoEpciViewSet-type-change-rates")

    def _rows(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return {row["uuid"]: row for row in response.json()["collectivities"]}

    def test_the_command_stores_each_commune_of_the_zone(self):
        self._create_scenario()

        call_command("compute_detection_type_overlaps", geozone_uuid=self.herault.uuid)

        stored = {
            row.commune_id: (row.year, row.detections_count, row.type_changing_count)
            for row in GeoCommuneTypeChange.objects.all()
        }
        self.assertEqual(
            stored,
            {
                # the detections outside any zone à enjeux are left out
                self.montpellier.id: (2024, 4, 1),
                self.beziers.id: (2024, 0, 0),
            },
        )

        # a re-run replaces them
        call_command("compute_detection_type_overlaps", geozone_uuid=self.herault.uuid)
        self.assertEqual(GeoCommuneTypeChange.objects.count(), 2)

    def test_departments_and_epcis_add_up_their_communes(self):
        self._create_scenario()
        call_command("compute_detection_type_overlaps", geozone_uuid=self.herault.uuid)

        herault = self._rows(self.department_url, q="34")[str(self.herault.uuid)]
        self.assertEqual(
            {key: value for key, value in herault.items() if key != "computedAt"},
            {
                "uuid": str(self.herault.uuid),
                "communesCount": 2,
                "computedCommunesCount": 2,
                "firstYear": 2024,
                "lastYear": 2024,
                "detectionsCount": 4,
                "typeChangingCount": 1,
            },
        )
        self.assertIsNotNone(herault["computedAt"])

        epci = self._rows(self.epci_url)[str(self.epci.uuid)]
        self.assertEqual(
            (epci["communesCount"], epci["detectionsCount"], epci["typeChangingCount"]),
            (1, 4, 1),
        )

    def test_not_computed_yet(self):
        rows = self._rows(self.department_url, q="34")

        self.assertEqual(rows[str(self.herault.uuid)]["computedCommunesCount"], 0)
        self.assertEqual(rows[str(self.herault.uuid)]["detectionsCount"], 0)
        self.assertIsNone(rows[str(self.herault.uuid)]["computedAt"])

    def test_follows_the_list_filters(self):
        rows = self._rows(self.department_url, q="30")

        self.assertNotIn(str(self.herault.uuid), rows)

    def test_super_admins_only(self):
        self.authenticate_user(create_admin(email="stored-rates-admin@example.com"))
        for url in (self.department_url, self.epci_url):
            self.assertEqual(
                self.client.get(url).status_code, status.HTTP_403_FORBIDDEN
            )

        self.unauthenticate()
        self.assertEqual(
            self.client.get(self.epci_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
