import datetime
import uuid

from django.contrib.gis.geos import Point
from django.urls import reverse
from rest_framework import status

from core.models import Detection, TileSetType
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionPrescriptionStatus,
    DetectionValidationStatus,
)
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.users import (
    create_super_admin,
    create_user_with_group,
)
from core.tests.fixtures.detection_data import (
    create_complete_detection_setup,
    create_detection,
    create_detection_data,
    create_detection_object,
    create_object_type,
    create_tile_set,
)
from core.tests.fixtures.geo_data import (
    create_complete_geo_hierarchy,
    create_montpellier_commune,
)


class DetectionDataViewSetTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email="ddadmin@test.com")
        self.geo_data = create_complete_geo_hierarchy()
        self.detection_setup = create_complete_detection_setup(
            commune=self.geo_data["communes"]["montpellier"],
        )
        self.detection_data = self.detection_setup["detection_data"]
        # Les lectures suivent maintenant la portée géographique du groupe : un compte
        # sans zone ne lit plus aucune donnée de détection.
        self.regular, _, _ = create_user_with_group(
            email="dduser@test.com",
            group_name="Montpellier data group",
            geo_zones=[self.geo_data["communes"]["montpellier"]],
        )

    def test_list_authenticated(self):
        self.authenticate_user(self.regular)
        url = reverse("DetectionDataViewSet-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_list_unauthenticated(self):
        url = reverse("DetectionDataViewSet-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_retrieve(self):
        self.authenticate_user(self.regular)
        url = reverse(
            "DetectionDataViewSet-detail",
            kwargs={"uuid": str(self.detection_data.uuid)},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_retrieve_nonexistent_returns_404(self):
        self.authenticate_user(self.regular)
        url = reverse("DetectionDataViewSet-detail", kwargs={"uuid": str(uuid.uuid4())})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_set_to_control_upgrades_not_verified_to_suspect(self):
        self.detection_data.detection_control_status = (
            DetectionControlStatus.NOT_CONTROLLED
        )
        self.detection_data.detection_validation_status = (
            DetectionValidationStatus.DETECTED_NOT_VERIFIED
        )
        self.detection_data.save()

        self.authenticate_user(self.super_admin)
        url = reverse(
            "DetectionDataViewSet-detail",
            kwargs={"uuid": str(self.detection_data.uuid)},
        )
        response = self.client.patch(
            url,
            {"detectionControlStatus": DetectionControlStatus.TO_CONTROL.value},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.detection_data.refresh_from_db()
        self.assertEqual(
            self.detection_data.detection_control_status,
            DetectionControlStatus.TO_CONTROL,
        )
        self.assertEqual(
            self.detection_data.detection_validation_status,
            DetectionValidationStatus.SUSPECT,
        )


class DetectionDataScopeTests(BaseAPITestCase):
    """Le queryset n'était pas borné : statuts de contrôle, dates de PV et références
    d'autorisation de n'importe quelle détection du territoire étaient lisibles."""

    def setUp(self):
        super().setUp()
        self.geo_data = create_complete_geo_hierarchy()
        self.communes = self.geo_data["communes"]

        self.montpellier_data = create_complete_detection_setup(
            commune=self.communes["montpellier"],
        )["detection_data"]
        self.nimes_data = create_complete_detection_setup(
            commune=self.communes["nimes"],
        )["detection_data"]

        self.user, _, _ = create_user_with_group(
            email="dd-scope@test.com",
            group_name="Montpellier dd group",
            geo_zones=[self.communes["montpellier"]],
        )
        self.authenticate_user(self.user)

    def test_list_excludes_data_outside_perimeter(self):
        response = self.client.get(reverse("DetectionDataViewSet-list"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data
        if isinstance(results, dict) and "results" in results:
            results = results["results"]
        uuids = [result["uuid"] for result in results]

        self.assertIn(str(self.montpellier_data.uuid), uuids)
        self.assertNotIn(str(self.nimes_data.uuid), uuids)

    def test_retrieve_outside_perimeter_returns_404(self):
        response = self.client.get(
            reverse(
                "DetectionDataViewSet-detail",
                kwargs={"uuid": str(self.nimes_data.uuid)},
            )
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_outside_perimeter_still_returns_403(self):
        # Le filtrage ne couvre que les méthodes sûres : une écriture doit rendre le 403
        # explicite du serializer, pas un 404 muet.
        response = self.client.patch(
            reverse(
                "DetectionDataViewSet-detail",
                kwargs={"uuid": str(self.nimes_data.uuid)},
            ),
            {"detectionControlStatus": DetectionControlStatus.CONTROLLED_FIELD},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class DetectionBulkUpdateTests(BaseAPITestCase):
    """Bulk edit via DetectionBulkUpdateService.update_multiple_detections."""

    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email="bulkadmin@test.com")
        self.tile_set = create_tile_set(name="Bulk 2024")

    def _create_not_verified_detection(self, bbox):
        detection_data = create_detection_data(
            detection_control_status=DetectionControlStatus.NOT_CONTROLLED,
            detection_validation_status=DetectionValidationStatus.DETECTED_NOT_VERIFIED,
        )
        return create_detection(
            detection_object=create_detection_object(),
            tile_set=self.tile_set,
            geometry=self.create_bbox_polygon(*bbox),
            detection_data=detection_data,
        )

    def test_bulk_control_status_persists_cascaded_validation_upgrade(self):
        """Editing only the control status must still persist the validation
        status that set_detection_control_status cascades (NOT_VERIFIED -> SUSPECT)."""
        from core.services.detection_bulk_update import DetectionBulkUpdateService

        detections = [
            self._create_not_verified_detection((3.86, 43.60, 3.87, 43.61)),
            self._create_not_verified_detection((3.88, 43.62, 3.89, 43.63)),
        ]

        DetectionBulkUpdateService(user=self.super_admin).update_multiple_detections(
            detections=detections,
            update_data={"detection_control_status": DetectionControlStatus.TO_CONTROL},
        )

        for detection in detections:
            detection.detection_data.refresh_from_db()
            self.assertEqual(
                detection.detection_data.detection_control_status,
                DetectionControlStatus.TO_CONTROL,
            )
            self.assertEqual(
                detection.detection_data.detection_validation_status,
                DetectionValidationStatus.SUSPECT,
            )


class DetectionBulkOfficialReportDateTests(BaseAPITestCase):
    """« Date du PV » on POST detection/multiple/."""

    URL = "/api/detection/multiple/"

    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email="bulkpv@test.com")
        tile_set = create_tile_set(name="Bulk PV 2024")
        self.detections = [
            create_detection(
                detection_object=create_detection_object(),
                tile_set=tile_set,
                geometry=self.create_bbox_polygon(*bbox),
                detection_data=create_detection_data(
                    detection_control_status=DetectionControlStatus.NOT_CONTROLLED,
                    detection_validation_status=DetectionValidationStatus.SUSPECT,
                ),
            )
            for bbox in ((3.86, 43.60, 3.87, 43.61), (3.88, 43.62, 3.89, 43.63))
        ]
        self.authenticate_user(self.super_admin)

    def _post(self, **fields):
        return self.client.post(
            self.URL,
            {"uuids": [str(detection.uuid) for detection in self.detections], **fields},
            format="json",
        )

    def _official_report_dates(self):
        dates = []
        for detection in self.detections:
            detection.detection_data.refresh_from_db()
            dates.append(detection.detection_data.official_report_date)
        return dates

    def test_sets_the_date_with_the_official_report_status(self):
        response = self._post(
            detectionControlStatus=DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
            officialReportDate="2025-03-12",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self._official_report_dates(), [datetime.date(2025, 3, 12)] * 2
        )

    def test_status_alone_keeps_an_existing_date(self):
        data = self.detections[0].detection_data
        data.official_report_date = datetime.date(2024, 1, 5)
        data.save()

        response = self._post(
            detectionControlStatus=DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self._official_report_dates(), [datetime.date(2024, 1, 5), None]
        )

    def test_date_without_the_official_report_status_is_refused(self):
        for fields in (
            {"officialReportDate": "2025-03-12"},
            {
                "detectionControlStatus": DetectionControlStatus.CONTROLLED_FIELD,
                "officialReportDate": "2025-03-12",
            },
        ):
            with self.subTest(fields=fields):
                response = self._post(**fields)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("officialReportDate", response.json())
                self.assertEqual(self._official_report_dates(), [None, None])

    def test_unauthenticated_is_refused(self):
        self.client.credentials()

        response = self._post(
            detectionControlStatus=DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
            officialReportDate="2025-03-12",
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class DetectionDataPrescriptionTests(BaseAPITestCase):
    """Prescription transitions via PATCH detection-data/<uuid>/.

    The detection object's type has a 10-year prescription duration, the edited
    detection sits on a 2024 tile set, so the prescription window covers tile sets
    dated in [2014-01-01, 2024-01-01).
    """

    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email="prescadmin@test.com")
        self.object_type = create_object_type(
            name="Prescriptible Pool", prescription_duration_years=10
        )
        self.detection_object = create_detection_object(object_type=self.object_type)
        # The default detection geometry (3.88, 43.61) sits in Montpellier; prescription
        # only copies onto tile sets whose geo_zones cover the detection.
        self.commune = create_montpellier_commune()
        self.tile_set_2024 = create_tile_set(
            name="Background 2024", date=datetime.date(2024, 1, 1)
        )
        self.tile_set_2024.geo_zones.add(self.commune)
        self.tile_set_2020 = create_tile_set(
            name="Background 2020", date=datetime.date(2020, 1, 1)
        )
        self.tile_set_2020.geo_zones.add(self.commune)

        self.current_data = create_detection_data(
            detection_control_status=DetectionControlStatus.NOT_CONTROLLED,
            detection_validation_status=DetectionValidationStatus.SUSPECT,
        )
        self.current_detection = create_detection(
            detection_object=self.detection_object,
            tile_set=self.tile_set_2024,
            detection_data=self.current_data,
        )

    def _patch_prescription(self, detection_data, prescription_status):
        self.authenticate_user(self.super_admin)
        url = reverse(
            "DetectionDataViewSet-detail", kwargs={"uuid": str(detection_data.uuid)}
        )
        return self.client.patch(
            url,
            {"detectionPrescriptionStatus": prescription_status},
            format="json",
        )

    def test_unprescribe_invalidates_past_detections_instead_of_deleting(self):
        past_data = create_detection_data(
            detection_control_status=DetectionControlStatus.NOT_CONTROLLED,
            detection_validation_status=DetectionValidationStatus.DETECTED_NOT_VERIFIED,
            detection_prescription_status=DetectionPrescriptionStatus.PRESCRIBED,
        )
        past_detection = create_detection(
            detection_object=self.detection_object,
            tile_set=self.tile_set_2020,
            detection_data=past_data,
        )
        self.current_data.detection_prescription_status = (
            DetectionPrescriptionStatus.PRESCRIBED
        )
        self.current_data.save()

        response = self._patch_prescription(
            self.current_data, DetectionPrescriptionStatus.NOT_PRESCRIBED
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(self.detection_object.detections.count(), 2)
        self.assertTrue(Detection.objects.filter(id=past_detection.id).exists())

        past_data.refresh_from_db()
        self.assertEqual(
            past_data.detection_validation_status,
            DetectionValidationStatus.INVALIDATED,
        )
        self.assertEqual(
            past_data.detection_prescription_status,
            DetectionPrescriptionStatus.NOT_PRESCRIBED,
        )
        self.assertEqual(past_data.user_last_update, self.super_admin)

        self.current_data.refresh_from_db()
        self.assertEqual(
            self.current_data.detection_validation_status,
            DetectionValidationStatus.SUSPECT,
        )
        self.assertEqual(
            self.current_data.detection_prescription_status,
            DetectionPrescriptionStatus.NOT_PRESCRIBED,
        )

    def test_prescribe_creates_missing_year_detections_without_duplicates(self):
        # A year of the window that already holds a detection -> no duplicate.
        tile_set_2022 = create_tile_set(
            name="Background 2022", date=datetime.date(2022, 1, 1)
        )
        tile_set_2022.geo_zones.add(self.commune)
        create_detection(
            detection_object=self.detection_object,
            tile_set=tile_set_2022,
            detection_data=create_detection_data(
                detection_control_status=DetectionControlStatus.NOT_CONTROLLED,
                detection_validation_status=DetectionValidationStatus.DETECTED_NOT_VERIFIED,
            ),
        )
        # An INDICATIVE tile set in the window -> never receives a copy.
        tile_set_indicative = create_tile_set(
            name="Indicative 2018",
            date=datetime.date(2018, 1, 1),
            tile_set_type=TileSetType.INDICATIVE,
        )

        response = self._patch_prescription(
            self.current_data, DetectionPrescriptionStatus.PRESCRIBED
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        detections = self.detection_object.detections
        # 2024 + 2022 existing, plus exactly one copy created for 2020.
        self.assertEqual(detections.count(), 3)
        self.assertEqual(detections.filter(tile_set=tile_set_2022).count(), 1)
        self.assertFalse(detections.filter(tile_set=tile_set_indicative).exists())

        created = detections.get(tile_set=self.tile_set_2020)
        self.assertEqual(
            created.detection_data.detection_prescription_status,
            DetectionPrescriptionStatus.PRESCRIBED,
        )
        self.assertEqual(
            created.detection_data.detection_validation_status,
            DetectionValidationStatus.SUSPECT,
        )


class DetectionDataLegacyReadScopeTests(BaseAPITestCase):
    """Même repli géométrique que DetectionObject, atteint ici par le préfixe
    detection__detection_object__."""

    def setUp(self):
        super().setUp()
        self.geo_data = create_complete_geo_hierarchy()

        # (3.3, 43.5) est dans l'Hérault des fixtures, (4.36, 43.84) dans le Gard.
        self.legacy_inside = create_detection_data()
        create_detection(
            detection_object=create_detection_object(
                object_type=create_object_type(name="Cabane")
            ),
            geometry=Point(3.3, 43.5, srid=4326),
            detection_data=self.legacy_inside,
        )
        self.legacy_outside = create_detection_data()
        create_detection(
            detection_object=create_detection_object(
                object_type=create_object_type(name="Mobil-home")
            ),
            geometry=Point(4.36, 43.84, srid=4326),
            detection_data=self.legacy_outside,
        )

        self.user, _, _ = create_user_with_group(
            email="dd-legacy-herault@test.com",
            group_name="DDTM 34 dd legacy",
            geo_zones=[self.geo_data["departments"]["herault"]],
        )
        self.authenticate_user(self.user)

    def test_list_keeps_legacy_inside_and_drops_legacy_outside(self):
        response = self.client.get(reverse("DetectionDataViewSet-list"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data
        if isinstance(results, dict) and "results" in results:
            results = results["results"]
        uuids = {result["uuid"] for result in results}
        self.assertIn(str(self.legacy_inside.uuid), uuids)
        self.assertNotIn(str(self.legacy_outside.uuid), uuids)
