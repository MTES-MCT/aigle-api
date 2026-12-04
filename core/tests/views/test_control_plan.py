from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.db import OperationalError, connection
from django.utils import timezone

from core.constants.control_plan import CONTROL_PLAN_HISTORY_CHANGE_REASON
from core.constants.geo import SRID
from core.models.control_plan import (
    ControlPlan,
    ControlPlanParcel,
    ControlPlanParcelObject,
    ControlPlanWave,
)
from core.models.detection import DetectionSource
from core.models.detection_authorization import DetectionAuthorization
from core.models.detection_data import (
    DetectionControlStatus,
    DetectionData,
    DetectionPrescriptionStatus,
    DetectionValidationStatus,
)
from core.models.geo_custom_zone import GeoCustomZone, GeoCustomZoneStatus
from core.models.tile_set import TileSetStatus, TileSetType
from core.models.user import UserRole
from core.models.user_action_log import UserActionLog
from core.models.user_group import FeatureFlag, UserGroupType
from core.permissions.detection import DetectionPermission
from core.permissions.scope import HEADER_NAME
from core.services.ddtm_activity import DdtmActivityService
from core.tests.fixtures.control_plan import (
    PARCEL_URL,
    PLAN_URL,
    WAVE_URL,
    ControlPlanTestCase,
)
from core.services.control_plan import ControlPlanService
from core.tests.fixtures.detection_data import (
    create_object_type_with_category,
    create_tile_set,
)
from core.tests.fixtures.geo_data import create_montpellier_mediterranee_epci
from core.tests.fixtures.users import (
    add_user_to_group,
    create_regular_user,
    create_user,
    create_user_group,
)


class ControlPlanAccessTests(ControlPlanTestCase):
    def test_unauthenticated_is_refused(self):
        self.assertEqual(self.client.get(PLAN_URL).status_code, 401)

    def test_a_user_without_the_flag_nor_internal_is_refused(self):
        outsider = create_regular_user(email="plan-outsider@test.com")
        add_user_to_group(
            outsider, create_user_group(name="Sans flag", geo_zones=[self.herault])
        )
        self.authenticate_user(outsider)

        self.assertEqual(self.client.get(PLAN_URL).status_code, 403)
        self.assertEqual(self.client.get(f"{PLAN_URL}groups/").status_code, 403)

    def test_a_member_of_a_flagged_group_sees_its_group(self):
        self.authenticate_user(self.writer)

        response = self.client.get(f"{PLAN_URL}groups/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    "uuid": str(self.group.uuid),
                    "name": self.group.name,
                    "userGroupType": self.group.user_group_type,
                    "canEdit": True,
                    "activeControlPlans": [],
                }
            ],
        )

    def test_an_internal_user_writes_on_a_group_without_the_flag(self):
        internal = create_user(email="plan-internal@test.com", is_staff=True)
        unflagged = create_user_group(name="Équipe test", geo_zones=[self.herault])
        unflagged.geo_custom_zones.add(self.zone_a)
        add_user_to_group(internal, unflagged)

        plan = self.create_plan(user=internal, user_group=unflagged)

        self.assertEqual(plan["userGroup"]["uuid"], str(unflagged.uuid))
        self.assertTrue(plan["canEdit"])

    def test_a_read_only_member_reads_but_cannot_write(self):
        plan = self.create_plan()
        self.authenticate_user(self.reader)

        response = self.client.get(f"{PLAN_URL}{plan['uuid']}/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["canEdit"])

        response = self.client.post(f"{PLAN_URL}{plan['uuid']}/close/")
        self.assertEqual(response.status_code, 403)
        response = self.create_wave(plan["uuid"])
        self.assertEqual(response.status_code, 403)

    def test_write_on_another_group_does_not_open_this_one(self):
        plan = self.create_plan()
        other_group = create_user_group(name="Autre groupe", geo_zones=[self.herault])
        other_group.feature_flags = [FeatureFlag.PLAN_DE_CONTROLE]
        other_group.save()
        add_user_to_group(self.reader, other_group)
        self.authenticate_user(self.reader)

        response = self.client.post(f"{PLAN_URL}{plan['uuid']}/close/")

        self.assertEqual(response.status_code, 403)

    def test_the_plan_of_another_group_is_not_found(self):
        plan = self.create_plan()
        stranger = create_regular_user(email="plan-stranger@test.com")
        other_group = create_user_group(name="Gard plan", geo_zones=[self.nimes])
        other_group.feature_flags = [FeatureFlag.PLAN_DE_CONTROLE]
        other_group.save()
        add_user_to_group(stranger, other_group)
        self.authenticate_user(stranger)

        self.assertEqual(self.client.get(f"{PLAN_URL}{plan['uuid']}/").status_code, 404)
        self.assertEqual(self.client.get(PLAN_URL).json(), [])

    def test_a_super_admin_acts_as_the_impersonated_group(self):
        plan = self.create_plan()
        super_admin = create_user(
            email="plan-super@test.com", user_role=UserRole.SUPER_ADMIN
        )
        self.authenticate_user(super_admin)

        response = self.client.get(
            f"{PLAN_URL}{plan['uuid']}/", **{HEADER_NAME: str(self.group.uuid)}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["canEdit"])

        unflagged = create_user_group(
            name="Groupe non flaggé", geo_zones=[self.herault]
        )
        response = self.client.get(PLAN_URL, **{HEADER_NAME: str(unflagged.uuid)})
        self.assertEqual(response.status_code, 403)


class ControlPlanLifecycleTests(ControlPlanTestCase):
    def test_a_group_runs_one_plan_per_collectivity(self):
        epci = create_montpellier_mediterranee_epci(
            department=self.herault, communes=[self.montpellier]
        )
        on_montpellier = self.create_plan()
        on_beziers = self.create_plan(collectivity=self.beziers)
        # an EPCI and a commune of it run side by side
        on_epci = self.create_plan(collectivity=epci)
        (group,) = self.client.get(f"{PLAN_URL}groups/").json()
        self.assertEqual(
            [plan["uuid"] for plan in group["activeControlPlans"]],
            # by collectivity name: « Montpellier » before « Montpellier Méditerranée… »
            [on_beziers["uuid"], on_montpellier["uuid"], on_epci["uuid"]],
        )
        self.assertEqual(
            group["activeControlPlans"][0]["collectivity"],
            {
                "uuid": str(self.beziers.uuid),
                "name": "Béziers",
                "code": self.beziers.iso_code,
                "geoZoneType": "COMMUNE",
            },
        )

        response = self.client.post(
            PLAN_URL,
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str(self.montpellier.uuid),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        # the plan to go to instead
        self.assertEqual(response.json()["controlPlanUuid"], on_montpellier["uuid"])

        # closed, it makes way for the next one
        self.client.post(f"{PLAN_URL}{on_montpellier['uuid']}/close/")
        next_plan = self.create_plan()
        self.assertEqual(next_plan["collectivity"]["uuid"], str(self.montpellier.uuid))

    def test_another_group_may_plan_the_same_collectivity(self):
        self.create_plan()
        plan = self.create_plan(user_group=self.create_other_group())

        self.assertEqual(plan["collectivity"]["uuid"], str(self.montpellier.uuid))

    def test_a_plan_runs_on_a_commune_or_an_epci_of_the_territory(self):
        self.authenticate_user(self.writer)
        for zone in (self.nimes, self.herault):
            response = self.client.post(
                PLAN_URL,
                {
                    "userGroupUuid": str(self.group.uuid),
                    "collectivityUuid": str(zone.uuid),
                },
                format="json",
            )
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn("collectivityUuid", response.json())

        response = self.client.post(
            PLAN_URL, {"userGroupUuid": str(self.group.uuid)}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_a_plan_is_named_after_its_collectivity_and_year_unless_named(self):
        plan = self.create_plan(name=None)

        self.assertEqual(
            plan["name"],
            f"Plan de contrôle Montpellier {timezone.localdate().year}",
        )

    def test_the_plans_of_a_same_year_are_told_apart(self):
        base = f"Plan de contrôle Montpellier {timezone.localdate().year}"
        names = []
        for _ in range(3):
            plan = self.create_plan(name=None)
            names.append(plan["name"])
            self.client.post(f"{PLAN_URL}{plan['uuid']}/close/")

        self.assertEqual(names, [base, f"{base} (2)", f"{base} (3)"])

    def test_the_collectivity_changes_until_the_first_validation(self):
        parcel = self.make_parcel()
        self.make_object(parcel)
        beziers_parcel = self.make_parcel(commune=self.beziers)
        self.make_object(beziers_parcel)
        on_beziers = self.create_plan(collectivity=self.beziers, name=None)
        plan = self.create_plan(name=None)
        wave = self.create_wave(plan["uuid"]).json()
        self.client.post(
            f"{PARCEL_URL}{self.section(plan['uuid'], 'PROPOSED')[0]['uuid']}/exclude/"
        )

        # another plan of the group runs there
        response = self.client.patch(
            f"{PLAN_URL}{plan['uuid']}/",
            {"collectivityUuid": str(self.beziers.uuid)},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["controlPlanUuid"], on_beziers["uuid"])
        self.client.delete(f"{PLAN_URL}{on_beziers['uuid']}/")

        response = self.client.patch(
            f"{PLAN_URL}{plan['uuid']}/",
            {"collectivityUuid": str(self.beziers.uuid)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["collectivity"]["name"], "Béziers")
        self.assertEqual(
            response.json()["name"],
            f"Plan de contrôle Béziers {timezone.localdate().year}",
        )
        # the draft and its exclusions were Montpellier's
        self.assertIsNone(response.json()["draftWave"])
        self.assertFalse(ControlPlanWave.objects.filter(uuid=wave["uuid"]).exists())
        self.assertEqual(self.section(plan["uuid"], "EXCLUDED"), [])

        self.create_wave(plan["uuid"])
        self.assertEqual(
            self.proposed_parcel_ids(plan["uuid"]), [beziers_parcel.id_parcellaire]
        )

        validated, _ = self.plan_and_validate()
        response = self.client.patch(
            f"{PLAN_URL}{validated['uuid']}/",
            {"collectivityUuid": str(self.beziers.uuid)},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("controlPlanUuid", response.json())

    def test_closing(self):
        plan = self.create_plan()

        response = self.client.post(f"{PLAN_URL}{plan['uuid']}/close/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["controlPlanStatus"], "CLOSED")
        self.assertFalse(response.json()["canEdit"])

    def test_a_plan_is_deleted_only_before_its_first_validation(self):
        parcel = self.make_parcel()
        self.make_object(parcel)

        plan = self.create_plan()
        response = self.client.delete(f"{PLAN_URL}{plan['uuid']}/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.client.get(PLAN_URL).json(), [])

        plan, _ = self.plan_and_validate()
        response = self.client.delete(f"{PLAN_URL}{plan['uuid']}/")
        self.assertEqual(response.status_code, 409)

    def test_a_group_without_active_zones_cannot_have_a_plan(self):
        self.group.geo_custom_zones.clear()
        self.authenticate_user(self.writer)

        response = self.client.post(
            PLAN_URL,
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str(self.montpellier.uuid),
                "name": "Plan sans zone",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("userGroupUuid", response.json())


class ControlPlanEligibilityTests(ControlPlanTestCase):
    def _proposed(self, collectivity=None, **criteria):
        plan = self.create_plan(collectivity=collectivity)
        response = self.create_wave(plan["uuid"], **criteria)
        self.assertEqual(response.status_code, 201, response.content)
        return set(self.proposed_parcel_ids(plan["uuid"]))

    def test_suspect_objects_not_controlled_are_proposed(self):
        eligible = self.make_parcel()
        self.make_object(eligible)
        controlled = self.make_parcel()
        self.make_object(
            controlled,
            detections=[{"control": DetectionControlStatus.CONTROLLED_FIELD}],
        )
        legal = self.make_parcel()
        self.make_object(
            legal, detections=[{"validation": DetectionValidationStatus.LEGITIMATE}]
        )

        self.assertEqual(self._proposed(), {eligible.id_parcellaire})

    def test_the_current_detection_decides_never_an_older_last_one(self):
        """A BACKGROUND tile set is not hidden by a newer PARTIAL one: both are « last ».
        The object was controlled on the newer one, so it must not be proposed — the
        plan would otherwise set it back to « À contrôler »."""
        partial = create_tile_set(
            name="Montpellier 2025 partiel",
            date=date(2025, 6, 1),
            tile_set_type=TileSetType.PARTIAL,
        )
        partial.geo_zones.add(self.montpellier)
        parcel = self.make_parcel()
        self.make_object(
            parcel,
            detections=[
                {"tile_set": self.ts_2024},
                {
                    "tile_set": partial,
                    "control": DetectionControlStatus.CONTROLLED_FIELD,
                },
            ],
        )

        self.assertEqual(self._proposed(), set())

    def test_a_deactivated_tile_set_holds_no_current_detection(self):
        deactivated = create_tile_set(
            name="Hérault 2025 désactivé",
            date=date(2025, 6, 1),
            tile_set_status=TileSetStatus.DEACTIVATED,
        )
        deactivated.geo_zones.add(self.herault)
        parcel = self.make_parcel()
        self.make_object(
            parcel,
            detections=[
                {"tile_set": self.ts_2024},
                {
                    "tile_set": deactivated,
                    "control": DetectionControlStatus.CONTROLLED_FIELD,
                },
            ],
        )

        self.assertEqual(self._proposed(), {parcel.id_parcellaire})

    def test_unverified_objects_enter_with_the_suspect_ones(self):
        parcel = self.make_parcel()
        self.make_object(
            parcel,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )

        self.assertEqual(self._proposed(), {parcel.id_parcellaire})

    def test_illegal_rides_with_suspect(self):
        parcel = self.make_parcel()
        self.make_object(
            parcel, detections=[{"validation": DetectionValidationStatus.ILLEGAL}]
        )

        self.assertEqual(self._proposed(), {parcel.id_parcellaire})

    def test_prescribed_objects_never_enter(self):
        parcel = self.make_parcel()
        self.make_object(
            parcel,
            detections=[{"prescription": DetectionPrescriptionStatus.PRESCRIBED}],
        )

        self.assertEqual(self._proposed(), set())

    def test_score_threshold_but_drawn_objects_bypass_it(self):
        low = self.make_parcel()
        self.make_object(low, detections=[{"score": 0.2}])
        drawn = self.make_parcel()
        self.make_object(
            drawn,
            detections=[{"score": 0.2, "source": DetectionSource.INTERFACE_DRAWN}],
        )

        self.assertEqual(self._proposed(), {drawn.id_parcellaire})

    def test_only_the_objects_in_the_selected_zones_even_drawn_ones(self):
        in_a = self.make_parcel()
        self.make_object(in_a)
        in_b = self.make_parcel()
        self.make_object(in_b, zones=("b",))
        outside = self.make_parcel()
        self.make_object(outside, zones=())
        drawn_outside = self.make_parcel()
        self.make_object(
            drawn_outside,
            zones=(),
            detections=[{"source": DetectionSource.INTERFACE_DRAWN}],
        )

        self.assertEqual(
            self._proposed(customZoneGroups=[[str(self.zone_a.uuid)]]),
            {in_a.id_parcellaire},
        )

    def test_object_types(self):
        cabane = self.make_parcel()
        self.make_object(cabane, object_type=self.cabane)
        piscine = self.make_parcel()
        self.make_object(piscine, object_type=self.piscine)

        self.assertEqual(
            self._proposed(objectTypesUuids=[str(self.piscine.uuid)]),
            {piscine.id_parcellaire},
        )

    def test_parcels_with_a_procedure_left_out_kept_alone_or_both(self):
        clean = self.make_parcel()
        self.make_object(clean)
        excluded = []
        for control in (
            DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
            DetectionControlStatus.ADMINISTRATIVE_CONSTRAINT,
            DetectionControlStatus.JUGEMENT,
        ):
            parcel = self.make_parcel()
            self.make_object(parcel)
            # another object of the parcel, on an older year
            self.make_object(
                parcel, detections=[{"tile_set": self.ts_2021, "control": control}]
            )
            excluded.append(parcel.id_parcellaire)
        dated = self.make_parcel()
        self.make_object(dated)
        self.make_object(
            dated,
            detections=[
                {
                    "control": DetectionControlStatus.REHABILITATED,
                    "official_report_date": date(2023, 3, 1),
                }
            ],
        )
        excluded.append(dated.id_parcellaire)

        self.assertEqual(self._proposed(), {clean.id_parcellaire})
        ControlPlan.objects.update(deleted=True)
        self.assertEqual(
            self._proposed(officialReportParcels="ANY"),
            {clean.id_parcellaire, *excluded},
        )
        ControlPlan.objects.update(deleted=True)
        self.assertEqual(self._proposed(officialReportParcels="WITH"), set(excluded))

    def test_parcels_with_an_authorization_left_out_kept_alone_or_both(self):
        clean = self.make_parcel()
        self.make_object(clean)
        parcel = self.make_parcel()
        self.make_object(parcel)
        _, (legal,) = self.make_object(
            parcel,
            detections=[{"validation": DetectionValidationStatus.LEGITIMATE}],
        )
        DetectionAuthorization.objects.create(
            detection_data=legal.detection_data,
            authorization_date=date(2022, 1, 1),
            authorization_id="PC0341722200001",
        )

        self.assertEqual(self._proposed(), {clean.id_parcellaire})
        ControlPlan.objects.update(deleted=True)
        self.assertEqual(
            self._proposed(authorizedParcels="ANY"),
            {clean.id_parcellaire, parcel.id_parcellaire},
        )
        ControlPlan.objects.update(deleted=True)
        self.assertEqual(
            self._proposed(authorizedParcels="WITH"), {parcel.id_parcellaire}
        )

    def test_objects_without_a_parcel_never_enter(self):
        self.make_object(None, commune=self.montpellier)

        self.assertEqual(self._proposed(), set())

    def test_the_plan_takes_the_parcels_of_its_collectivity(self):
        montpellier = self.make_parcel()
        self.make_object(montpellier)
        beziers = self.make_parcel(commune=self.beziers)
        self.make_object(beziers)

        self.assertEqual(
            self._proposed(collectivity=self.beziers), {beziers.id_parcellaire}
        )
        ControlPlan.objects.update(deleted=True)
        self.assertEqual(self._proposed(), {montpellier.id_parcellaire})

    def test_an_epci_takes_the_parcels_of_its_communes(self):
        epci = create_montpellier_mediterranee_epci(
            department=self.herault, communes=[self.montpellier]
        )
        montpellier = self.make_parcel()
        self.make_object(montpellier)
        beziers = self.make_parcel(commune=self.beziers)
        self.make_object(beziers)

        self.assertEqual(
            self._proposed(collectivity=epci), {montpellier.id_parcellaire}
        )

    def test_inactive_or_foreign_zones_are_refused(self):
        plan = self.create_plan()
        foreign = GeoCustomZone.objects.create(
            name="Zone d'un autre groupe",
            geometry=self.create_bbox_polygon(2.5, 42.5, 5.0, 45.0),
        )

        response = self.create_wave(
            plan["uuid"], customZoneGroups=[[str(foreign.uuid)]]
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("customZoneGroups", response.json()["criteria"])

        self.zone_b.geo_custom_zone_status = GeoCustomZoneStatus.INACTIVE
        self.zone_b.save()
        response = self.create_wave(plan["uuid"])
        self.assertEqual(response.status_code, 400)

    def test_malformed_criteria_are_refused(self):
        plan = self.create_plan()

        response = self.create_wave(
            plan["uuid"], sort="SMALL_PARCELS", customZoneGroups=[]
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()["criteria"]), {"sort", "customZoneGroups"})


class ControlPlanRankingTests(ControlPlanTestCase):
    def _ranked(self, **criteria):
        plan = self.create_plan()
        response = self.create_wave(plan["uuid"], **criteria)
        self.assertEqual(response.status_code, 201, response.content)
        return self.section(plan["uuid"], "PROPOSED")

    def setUp(self):
        super().setUp()
        # a: one object in the priority zone, seen since 2021
        self.parcel_a = self.make_parcel()
        self.make_object(
            self.parcel_a,
            detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
        )
        # b: two objects in the second zone, both new in 2024
        self.parcel_b = self.make_parcel()
        self.make_object(self.parcel_b, zones=("b",))
        self.make_object(self.parcel_b, zones=("b",), object_type=self.piscine)
        # c: three objects of the second zone, all there since 2021
        self.parcel_c = self.make_parcel()
        for _ in range(3):
            self.make_object(
                self.parcel_c,
                zones=("b",),
                detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
            )

    def _order(self, rows):
        return [row["idParcellaire"] for row in rows]

    def test_the_zones_filter_but_never_rank(self):
        rows = self._ranked(
            customZoneGroups=[[str(self.zone_b.uuid)], [str(self.zone_a.uuid)]]
        )

        self.assertEqual(
            self._order(rows),
            [
                self.parcel_c.id_parcellaire,
                self.parcel_b.id_parcellaire,
                self.parcel_a.id_parcellaire,
            ],
        )
        self.assertEqual([row["rank"] for row in rows], [1, 2, 3])

    def test_a_wave_stored_before_the_sort_is_ordered_by_objects(self):
        plan = self.create_plan()
        response = self.create_wave(plan["uuid"])
        self.assertEqual(response.status_code, 201, response.content)
        wave = ControlPlanWave.objects.get(uuid=response.json()["uuid"])
        del wave.criteria["sort"]
        wave.criteria["ranking_criteria"] = ["SMALL_PARCELS", "OBJECTS_COUNT"]
        wave.save()

        response = self.client.patch(
            f"{WAVE_URL}{wave.uuid}/", {"parcelsCount": 10}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self._order(self.section(plan["uuid"], "PROPOSED")),
            [
                self.parcel_c.id_parcellaire,
                self.parcel_b.id_parcellaire,
                self.parcel_a.id_parcellaire,
            ],
        )

    def test_the_sort_defaults_to_objects_count(self):
        plan = self.create_plan()

        response = self.create_wave(plan["uuid"])

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["criteria"]["sort"], "OBJECTS_COUNT")

    def test_objects_count_first_the_most_recent_next(self):
        # two objects like b, but seen since 2021: b, newer, goes first
        parcel_d = self.make_parcel()
        for _ in range(2):
            self.make_object(
                parcel_d,
                detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
            )

        rows = self._ranked(sort="OBJECTS_COUNT")

        self.assertEqual(
            self._order(rows),
            [
                self.parcel_c.id_parcellaire,
                self.parcel_b.id_parcellaire,
                parcel_d.id_parcellaire,
                self.parcel_a.id_parcellaire,
            ],
        )

    def test_recent_detections_first_the_most_objects_next(self):
        rows = self._ranked(sort="RECENT_DETECTION")

        # b first seen in 2024; a and c in 2021, c with more objects
        self.assertEqual(
            self._order(rows),
            [
                self.parcel_b.id_parcellaire,
                self.parcel_c.id_parcellaire,
                self.parcel_a.id_parcellaire,
            ],
        )

    def test_the_sort_picks_the_parcels_of_the_proposal(self):
        plan = self.create_plan()
        response = self.create_wave(plan["uuid"], parcels_count=1)
        self.assertEqual(
            self._order(self.section(plan["uuid"], "PROPOSED")),
            [self.parcel_c.id_parcellaire],
        )

        response = self.client.patch(
            f"{WAVE_URL}{response.json()['uuid']}/",
            {"criteria": self.criteria(sort="RECENT_DETECTION")},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self._order(self.section(plan["uuid"], "PROPOSED")),
            [self.parcel_b.id_parcellaire],
        )

    def test_the_cadastral_order_breaks_the_last_ties(self):
        twin = self.make_parcel()
        self.make_object(
            twin, detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}]
        )

        rows = self._ranked()

        self.assertEqual(
            self._order(rows)[-2:],
            sorted([self.parcel_a.id_parcellaire, twin.id_parcellaire]),
        )

    def test_the_ranking_is_explained(self):
        rows = self._ranked()

        first = next(
            row for row in rows if row["idParcellaire"] == self.parcel_a.id_parcellaire
        )
        self.assertEqual(first["objectsCount"], 1)
        self.assertEqual(first["newObjectsCount"], 0)
        self.assertFalse(first["addedByAgent"])
        self.assertEqual(first["zoneNames"], ["Zones agricoles plan"])
        self.assertEqual(
            first["objectTypes"],
            [
                {
                    "uuid": str(self.cabane.uuid),
                    "name": self.cabane.name,
                    "color": self.cabane.color,
                    "count": 1,
                }
            ],
        )
        self.assertEqual(first["commune"]["name"], self.montpellier.name)
        self.assertIsNone(first["followUpStatus"])
        self.assertEqual(len(first["detectionObjectUuids"]), 1)
        self.assertFalse(first["fromWaitingList"])
        (live,) = first["objects"]
        self.assertEqual(live["objectType"]["name"], self.cabane.name)
        self.assertEqual(live["validationStatus"], DetectionValidationStatus.SUSPECT)
        self.assertFalse(live["isNew"])
        self.assertEqual(live["geometry"]["type"], "Point")


class ControlPlanPrescriptionTests(ControlPlanTestCase):
    """« Bientôt prescrites »: built when first seen, at the latest, if an older
    millésime saw the place without the object."""

    def setUp(self):
        super().setUp()
        self.ts_2018 = create_tile_set(name="Hérault 2018", date=date(2018, 6, 1))
        # older still, but the detection never ran on it: not a millésime that counts
        self.ts_2015 = create_tile_set(name="Hérault 2015", date=date(2015, 6, 1))
        for tile_set in (self.ts_2018, self.ts_2015):
            tile_set.geo_zones.add(self.herault)

        # seen in 2021, prescribed next year whatever the year the tests run
        self.year = timezone.localdate().year
        self.cabane.prescription_duration_years = self.year + 1 - 2021
        self.cabane.save()

        # appeared between 2018 and 2021
        self.parcel_soon = self.make_parcel()
        self.make_object(
            self.parcel_soon,
            detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
        )
        # already on the first millésime: built when, nobody knows
        self.parcel_old = self.make_parcel()
        for _ in range(2):
            self.make_object(
                self.parcel_old,
                detections=[
                    {"tile_set": self.ts_2018},
                    {"tile_set": self.ts_2021},
                    {"tile_set": self.ts_2024},
                ],
            )
        # appeared in 2024: prescribed three years after parcel_soon
        self.parcel_recent = self.make_parcel()
        self.make_object(self.parcel_recent)
        # no prescription for this type
        self.parcel_pool = self.make_parcel()
        self.make_object(
            self.parcel_pool,
            object_type=self.piscine,
            detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
        )

    def _ranked(self, **criteria):
        plan = self.create_plan()
        response = self.create_wave(plan["uuid"], **criteria)
        self.assertEqual(response.status_code, 201, response.content)
        return {
            row["idParcellaire"]: row for row in self.section(plan["uuid"], "PROPOSED")
        }, [row["idParcellaire"] for row in self.section(plan["uuid"], "PROPOSED")]

    def test_the_nearest_prescription_first(self):
        rows, order = self._ranked(sort="PRESCRIPTION_SOON")

        # the undated ones last, the one with more objects first
        self.assertEqual(
            order,
            [
                self.parcel_soon.id_parcellaire,
                self.parcel_recent.id_parcellaire,
                self.parcel_old.id_parcellaire,
                self.parcel_pool.id_parcellaire,
            ],
        )
        self.assertEqual(
            {parcel_id: row["prescriptionDate"] for parcel_id, row in rows.items()},
            {
                self.parcel_soon.id_parcellaire: f"{self.year + 1}-06-01",
                self.parcel_old.id_parcellaire: None,
                self.parcel_recent.id_parcellaire: f"{self.year + 4}-06-01",
                self.parcel_pool.id_parcellaire: None,
            },
        )

    def test_a_past_prescription_is_not_soon(self):
        self.cabane.prescription_duration_years = 1
        self.cabane.save()

        rows, _ = self._ranked(sort="PRESCRIPTION_SOON")

        self.assertIsNone(rows[self.parcel_soon.id_parcellaire]["prescriptionDate"])

    def test_not_estimated_without_the_sort(self):
        rows, _ = self._ranked(sort="OBJECTS_COUNT")

        self.assertIsNone(rows[self.parcel_soon.id_parcellaire]["prescriptionDate"])

    def test_the_validation_keeps_the_estimate(self):
        plan, _ = self.plan_and_validate(sort="PRESCRIPTION_SOON")

        rows = {
            row["idParcellaire"]: row for row in self.section(plan["uuid"], "PLANNED")
        }
        self.assertEqual(
            rows[self.parcel_soon.id_parcellaire]["prescriptionDate"],
            f"{self.year + 1}-06-01",
        )


class ControlPlanSuccessivePlansTests(ControlPlanTestCase):
    """A group runs one plan at a time; another group may plan the same objects."""

    def setUp(self):
        super().setUp()
        self.shared_parcel = self.make_parcel()
        self.make_object(self.shared_parcel)
        self.make_object(self.shared_parcel, object_type=self.piscine)
        self.pool_parcel = self.make_parcel()
        self.make_object(self.pool_parcel, object_type=self.piscine)

    def _pools_wave(self, plan):
        response = self.create_wave(
            plan["uuid"], objectTypesUuids=[str(self.piscine.uuid)]
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_a_closed_plan_lets_its_parcels_go(self):
        cabins_plan, _ = self.plan_and_validate(
            name="Cabanes", objectTypesUuids=[str(self.cabane.uuid)]
        )
        self.client.post(f"{PLAN_URL}{cabins_plan['uuid']}/close/")

        pools_plan = self.create_plan(name="Piscines")
        self._pools_wave(pools_plan)

        self.assertEqual(
            sorted(self.proposed_parcel_ids(pools_plan["uuid"])),
            sorted(
                [self.shared_parcel.id_parcellaire, self.pool_parcel.id_parcellaire]
            ),
        )

    def test_an_object_another_group_planned_joins_the_plan_as_it_is(self):
        other_plan = self.create_plan(
            name="Cabanes de la commune", user_group=self.create_other_group()
        )
        other_wave = self.create_wave(
            other_plan["uuid"], objectTypesUuids=[str(self.cabane.uuid)]
        ).json()
        response = self.client.post(f"{WAVE_URL}{other_wave['uuid']}/validate/")
        self.assertEqual(response.status_code, 200, response.content)

        # « À contrôler » by the other group: proposed all the same
        plan, result = self.plan_and_validate(
            name="Cabanes", objectTypesUuids=[str(self.cabane.uuid)]
        )
        self.assertEqual(result["plannedParcelsCount"], 1)
        plan_object = ControlPlanParcelObject.objects.get(
            control_plan_parcel__control_plan__uuid=plan["uuid"]
        )
        self.assertEqual(
            plan_object.previous_control_status, DetectionControlStatus.TO_CONTROL
        )

        # removed from this plan, it stays the other group's
        (row,) = self.section(plan["uuid"], "PLANNED")
        response = self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            DetectionData.objects.get(
                detection__detection_object=plan_object.detection_object
            ).detection_control_status,
            DetectionControlStatus.TO_CONTROL,
        )

    def test_the_first_plan_removed_first_hands_its_statuses_over(self):
        parcel = self.make_parcel()
        detection_object, (detection,) = self.make_object(
            parcel,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        criteria = {
            "objectTypesUuids": [str(self.cabane.uuid)],
            "validationStatuses": [
                DetectionValidationStatus.DETECTED_NOT_VERIFIED,
                DetectionValidationStatus.SUSPECT,
            ],
        }
        # the other group switches it first, this plan takes it « À contrôler »
        other_plan, _ = self.plan_and_validate(
            name="Cabanes de la commune",
            user_group=self.create_other_group(),
            **criteria,
        )
        plan, _ = self.plan_and_validate(name="Cabanes", **criteria)

        for removed in (other_plan, plan):
            for row in self.section(removed["uuid"], "PLANNED"):
                if row["idParcellaire"] == parcel.id_parcellaire:
                    response = self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")
                    self.assertEqual(response.status_code, 200, response.content)

        detection_data = DetectionData.objects.get(id=detection.detection_data_id)
        self.assertEqual(
            detection_data.detection_control_status,
            DetectionControlStatus.NOT_CONTROLLED,
        )
        self.assertEqual(
            detection_data.detection_validation_status,
            DetectionValidationStatus.DETECTED_NOT_VERIFIED,
        )

    def test_the_other_parcels_to_control_say_where_they_come_from(self):
        # left « À contrôler » by the group's previous plan
        closed_plan, _ = self.plan_and_validate(
            name="Plan 2025", objectTypesUuids=[str(self.cabane.uuid)]
        )
        self.client.post(f"{PLAN_URL}{closed_plan['uuid']}/close/")
        # planned by another group's plan
        other_group_parcel = self.make_parcel()
        other_object, (other_detection,) = self.make_object(other_group_parcel)
        other_group = create_user_group(name="Autre DDTM", geo_zones=[self.herault])
        other_plan = ControlPlan.objects.create(
            user_group=other_group, name="Plan secret"
        )
        ControlPlanParcelObject.objects.create(
            control_plan_parcel=ControlPlanParcel.objects.create(
                control_plan=other_plan,
                parcel=other_group_parcel,
                id_parcellaire=other_group_parcel.id_parcellaire,
                prefix=other_group_parcel.prefix,
                section=other_group_parcel.section,
                num_parcel=other_group_parcel.num_parcel,
                commune=other_group_parcel.commune,
                control_plan_parcel_status="PLANNED",
                rank=1,
            ),
            detection_object=other_object,
            previous_validation_status=DetectionValidationStatus.SUSPECT,
        )
        DetectionData.objects.filter(id=other_detection.detection_data_id).update(
            detection_control_status=DetectionControlStatus.TO_CONTROL
        )
        # set to control without a plan
        by_hand_parcel = self.make_parcel()
        self.make_object(
            by_hand_parcel, detections=[{"control": DetectionControlStatus.TO_CONTROL}]
        )

        plan = self.create_plan(name="Plan 2026")
        response = self.client.get(f"{PLAN_URL}{plan['uuid']}/out-of-plan/")

        self.assertEqual(response.status_code, 200, response.content)
        origins = {
            row["idParcellaire"]: row["origins"] for row in response.json()["results"]
        }
        self.assertEqual(
            origins,
            {
                self.shared_parcel.id_parcellaire: [
                    {
                        "type": "CLOSED_PLAN",
                        "uuid": closed_plan["uuid"],
                        "name": "Plan 2025",
                    },
                ],
                other_group_parcel.id_parcellaire: [{"type": "OTHER_GROUP_PLAN"}],
                by_hand_parcel.id_parcellaire: [{"type": "NONE"}],
            },
        )

        # a plan's own parcels are not « other » parcels
        response = self.client.post(
            f"{WAVE_URL}{self._pools_wave(plan)['uuid']}/validate/"
        )
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.get(f"{PLAN_URL}{plan['uuid']}/out-of-plan/")
        self.assertEqual(
            sorted(row["idParcellaire"] for row in response.json()["results"]),
            sorted([other_group_parcel.id_parcellaire, by_hand_parcel.id_parcellaire]),
        )

    def test_the_origin_is_the_plan_that_planned_the_object_last(self):
        first_plan, _ = self.plan_and_validate(
            name="Plan 2024", objectTypesUuids=[str(self.piscine.uuid)]
        )
        self.client.post(f"{PLAN_URL}{first_plan['uuid']}/close/")
        # controlled, then back to « Non contrôlé »: plannable again
        DetectionData.objects.filter(
            detection__detection_object__parcel=self.pool_parcel
        ).update(detection_control_status=DetectionControlStatus.NOT_CONTROLLED)
        second_plan, _ = self.plan_and_validate(
            name="Plan 2025", objectTypesUuids=[str(self.piscine.uuid)]
        )
        self.client.post(f"{PLAN_URL}{second_plan['uuid']}/close/")

        plan = self.create_plan(name="Plan 2026")
        response = self.client.get(f"{PLAN_URL}{plan['uuid']}/out-of-plan/")

        origins = {
            row["idParcellaire"]: row["origins"] for row in response.json()["results"]
        }
        self.assertEqual(
            origins[self.pool_parcel.id_parcellaire],
            [{"type": "CLOSED_PLAN", "uuid": second_plan["uuid"], "name": "Plan 2025"}],
        )


class ControlPlanAdjustmentTests(ControlPlanTestCase):
    def setUp(self):
        super().setUp()
        # by objects count: 0, 1, 2; by recency: 2 (new in 2024), 0, 1
        self.parcels = [self.make_parcel() for _ in range(3)]
        for count, parcel in enumerate(self.parcels):
            for _ in range(3 - count):
                self.make_object(
                    parcel,
                    detections=(
                        [{"tile_set": self.ts_2024}]
                        if count == 2
                        else [{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}]
                    ),
                )
        self.plan = self.create_plan()
        response = self.create_wave(self.plan["uuid"], parcels_count=1)
        self.assertEqual(response.status_code, 201, response.content)
        self.wave = response.json()

    def test_the_proposal_and_its_waiting_list(self):
        self.assertEqual(
            self.wave["proposal"],
            {
                "proposedCount": 1,
                "waitingCount": 2,
                "addedCount": 0,
                "excludedCount": 0,
                "objectsCount": 3,
                "unverifiedObjectsCount": 0,
            },
        )
        self.assertEqual(self.wave["eligibleParcelsCount"], 3)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[0].id_parcellaire],
        )
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "WAITING"),
            [self.parcels[1].id_parcellaire, self.parcels[2].id_parcellaire],
        )

    def test_excluding_brings_the_next_parcel_in_and_restoring_puts_it_back(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]

        response = self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[1].id_parcellaire],
        )
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "EXCLUDED"),
            [self.parcels[0].id_parcellaire],
        )

        response = self.client.post(f"{PARCEL_URL}{first['uuid']}/restore/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[0].id_parcellaire],
        )

    def test_the_validated_parcels_are_ranked_without_the_holes_of_the_exclusions(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")
        self.client.patch(
            f"{WAVE_URL}{self.wave['uuid']}/", {"parcelsCount": 2}, format="json"
        )

        response = self.client.post(f"{WAVE_URL}{self.wave['uuid']}/validate/")
        self.assertEqual(response.status_code, 200, response.content)

        planned = self.section(self.plan["uuid"], "PLANNED")
        self.assertEqual(
            [(row["idParcellaire"], row["rank"]) for row in planned],
            [
                (self.parcels[1].id_parcellaire, 1),
                (self.parcels[2].id_parcellaire, 2),
            ],
        )

    def test_excluding_tells_the_parcel_that_takes_its_place(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]

        response = self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["replacement"]["idParcellaire"],
            self.parcels[1].id_parcellaire,
        )
        (proposed,) = self.section(self.plan["uuid"], "PROPOSED")
        self.assertTrue(proposed["fromWaitingList"])

        # a waiting parcel leaves no place to take
        waiting = self.section(self.plan["uuid"], "WAITING")[0]
        response = self.client.post(f"{PARCEL_URL}{waiting['uuid']}/exclude/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["replacement"])

    def test_the_objects_shown_are_those_left_to_treat(self):
        (proposed,) = self.section(self.plan["uuid"], "PROPOSED")
        self.assertEqual(len(proposed["objects"]), 3)

        # found legal since the proposal was computed
        DetectionData.objects.filter(
            detection__detection_object__uuid=proposed["objects"][0]["uuid"]
        ).update(detection_validation_status=DetectionValidationStatus.LEGITIMATE)

        (proposed,) = self.section(self.plan["uuid"], "PROPOSED")
        self.assertEqual(len(proposed["objects"]), 2)
        # what the ranking saw stays
        self.assertEqual(proposed["objectsCount"], 3)

    def test_a_recomputation_keeps_the_exclusions(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")

        response = self.client.patch(
            f"{WAVE_URL}{self.wave['uuid']}/",
            {"parcelsCount": 5, "criteria": self.criteria(sort="RECENT_DETECTION")},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["parcelsCount"], 5)
        self.assertEqual(
            set(self.proposed_parcel_ids(self.plan["uuid"])),
            {self.parcels[1].id_parcellaire, self.parcels[2].id_parcellaire},
        )
        self.assertEqual(response.json()["proposal"]["excludedCount"], 1)

    def test_restoring_after_a_recomputation_takes_the_new_rank(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")
        response = self.client.patch(
            f"{WAVE_URL}{self.wave['uuid']}/",
            {"parcelsCount": 1, "criteria": self.criteria(sort="RECENT_DETECTION")},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

        self.client.post(f"{PARCEL_URL}{first['uuid']}/restore/")

        # by recency now: the restored parcel second, no rank shared
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[2].id_parcellaire],
        )
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "WAITING"),
            [self.parcels[0].id_parcellaire, self.parcels[1].id_parcellaire],
        )
        ranks = list(
            ControlPlanParcel.objects.filter(
                control_plan__uuid=self.plan["uuid"]
            ).values_list("rank", flat=True)
        )
        self.assertEqual(len(ranks), len(set(ranks)))

        response = self.client.post(f"{WAVE_URL}{self.wave['uuid']}/validate/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "PLANNED"),
            [self.parcels[2].id_parcellaire],
        )

    def test_one_draft_at_a_time(self):
        response = self.create_wave(self.plan["uuid"])

        self.assertEqual(response.status_code, 409)

    def test_dropping_the_draft_keeps_its_exclusions(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")

        response = self.client.delete(f"{WAVE_URL}{self.wave['uuid']}/")

        self.assertEqual(response.status_code, 204)
        self.assertIsNone(
            self.client.get(f"{PLAN_URL}{self.plan['uuid']}/").json()["draftWave"]
        )
        response = self.create_wave(self.plan["uuid"])
        self.assertEqual(response.status_code, 201)
        self.assertNotIn(
            self.parcels[0].id_parcellaire, self.proposed_parcel_ids(self.plan["uuid"])
        )

    def test_a_reader_cannot_exclude(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.authenticate_user(self.reader)

        response = self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")

        self.assertEqual(response.status_code, 403)

    def _include_last(self):
        last = self.section(self.plan["uuid"], "WAITING")[-1]
        response = self.client.post(f"{PARCEL_URL}{last['uuid']}/include/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["addedByAgent"])
        return last

    def _proposal(self):
        return self.client.get(f"{WAVE_URL}{self.wave['uuid']}/").json()["proposal"]

    def test_a_waiting_parcel_is_added_on_top_of_the_count(self):
        self._include_last()

        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[0].id_parcellaire, self.parcels[2].id_parcellaire],
        )
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "WAITING"),
            [self.parcels[1].id_parcellaire],
        )
        proposal = self._proposal()
        self.assertEqual(
            (
                proposal["proposedCount"],
                proposal["waitingCount"],
                proposal["addedCount"],
            ),
            (2, 1, 1),
        )

        # an exclusion still brings the next waiting parcel in, the addition stays
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.client.post(f"{PARCEL_URL}{first['uuid']}/exclude/")
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[1].id_parcellaire, self.parcels[2].id_parcellaire],
        )

    def test_an_added_parcel_is_put_back_at_its_rank(self):
        last = self._include_last()

        response = self.client.post(f"{PARCEL_URL}{last['uuid']}/put-back/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["addedByAgent"])
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "WAITING"),
            [self.parcels[1].id_parcellaire, self.parcels[2].id_parcellaire],
        )

    def test_an_excluded_addition_is_restored_to_the_waiting_list(self):
        last = self._include_last()
        self.client.post(f"{PARCEL_URL}{last['uuid']}/exclude/")

        response = self.client.post(f"{PARCEL_URL}{last['uuid']}/restore/")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[0].id_parcellaire],
        )

    def test_only_a_waiting_parcel_is_added_and_only_an_addition_put_back(self):
        first = self.section(self.plan["uuid"], "PROPOSED")[0]
        waiting = self.section(self.plan["uuid"], "WAITING")[0]

        self.assertEqual(
            self.client.post(f"{PARCEL_URL}{first['uuid']}/include/").status_code, 409
        )
        self.assertEqual(
            self.client.post(f"{PARCEL_URL}{waiting['uuid']}/put-back/").status_code,
            409,
        )

    def test_a_reader_cannot_add(self):
        waiting = self.section(self.plan["uuid"], "WAITING")[0]
        self.authenticate_user(self.reader)

        response = self.client.post(f"{PARCEL_URL}{waiting['uuid']}/include/")

        self.assertEqual(response.status_code, 403)

    def test_a_recomputation_keeps_the_additions(self):
        self._include_last()

        response = self.client.patch(
            f"{WAVE_URL}{self.wave['uuid']}/",
            {
                "parcelsCount": 1,
                "criteria": self.criteria(),
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"]),
            [self.parcels[0].id_parcellaire, self.parcels[2].id_parcellaire],
        )

    def test_validation_plans_the_additions(self):
        self._include_last()

        response = self.client.post(f"{WAVE_URL}{self.wave['uuid']}/validate/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["plannedParcelsCount"], 2)
        self.assertEqual(
            self.proposed_parcel_ids(self.plan["uuid"], "PLANNED"),
            [self.parcels[0].id_parcellaire, self.parcels[2].id_parcellaire],
        )


class ControlPlanEligibleCountTests(ControlPlanTestCase):
    def setUp(self):
        super().setUp()
        # objects: 3, 2, 1 and 1
        self.parcels = [self.make_parcel() for _ in range(4)]
        for parcel, objects_count in zip(self.parcels, (3, 2, 1, 1)):
            for _ in range(objects_count):
                self.make_object(parcel)
        controlled = self.make_parcel()
        self.make_object(
            controlled,
            detections=[{"control": DetectionControlStatus.CONTROLLED_FIELD}],
        )
        self.plan = self.create_plan()

    def count(self, plan_uuid=None, collectivity=None, **criteria):
        return self.client.post(
            f"{PLAN_URL}eligible-count/",
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str((collectivity or self.montpellier).uuid),
                "controlPlanUuid": plan_uuid or self.plan["uuid"],
                "criteria": self.criteria(**criteria),
            },
            format="json",
        )

    def test_the_count_is_what_a_wave_would_find(self):
        response = self.count()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(), {"eligibleParcelsCount": 4, "eligibleObjectsCount": 7}
        )

        # nothing stored
        self.assertFalse(ControlPlanWave.objects.exists())
        self.assertFalse(ControlPlanParcel.objects.exists())

        wave = self.create_wave(self.plan["uuid"], parcels_count=1)
        self.assertEqual(wave.status_code, 201, wave.content)
        self.assertEqual(wave.json()["eligibleParcelsCount"], 4)

    def test_a_plan_still_to_create_is_counted_on_its_collectivity(self):
        beziers = self.make_parcel(commune=self.beziers)
        self.make_object(beziers)

        response = self.client.post(
            f"{PLAN_URL}eligible-count/",
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str(self.beziers.uuid),
                "criteria": self.criteria(),
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(), {"eligibleParcelsCount": 1, "eligibleObjectsCount": 1}
        )

    def test_the_proposed_parcels_of_the_draft_still_count(self):
        wave = self.create_wave(self.plan["uuid"], parcels_count=1).json()

        response = self.count()

        self.assertEqual(
            response.json()["eligibleParcelsCount"], wave["eligibleParcelsCount"]
        )
        self.assertEqual(response.json()["eligibleParcelsCount"], 4)

    def test_planned_and_excluded_parcels_are_not_counted(self):
        first = self.create_wave(self.plan["uuid"], parcels_count=1).json()
        self.client.post(f"{WAVE_URL}{first['uuid']}/validate/")
        # still eligible on its own, but its parcel is in the plan
        self.make_object(self.parcels[0])
        second = self.create_wave(self.plan["uuid"], parcels_count=1).json()
        proposed = self.section(self.plan["uuid"], "PROPOSED")[0]
        self.assertEqual(proposed["idParcellaire"], self.parcels[1].id_parcellaire)
        self.client.post(f"{PARCEL_URL}{proposed['uuid']}/exclude/")

        response = self.count()

        self.assertEqual(
            response.json(), {"eligibleParcelsCount": 2, "eligibleObjectsCount": 2}
        )
        recomputed = self.client.patch(
            f"{WAVE_URL}{second['uuid']}/",
            {"criteria": self.criteria()},
            format="json",
        )
        self.assertEqual(recomputed.json()["eligibleParcelsCount"], 2)

    def test_invalid_criteria_are_refused(self):
        response = self.count(sort="SMALL_PARCELS", customZoneGroups=[])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()["criteria"]), {"sort", "customZoneGroups"})

        response = self.count(collectivity=self.nimes)
        self.assertEqual(response.status_code, 400)
        self.assertIn("collectivityUuid", response.json())

        response = self.client.post(f"{PLAN_URL}eligible-count/", {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            set(response.json()), {"criteria", "userGroupUuid", "collectivityUuid"}
        )

    def test_a_reader_is_refused(self):
        self.authenticate_user(self.reader)

        self.assertEqual(self.count().status_code, 403)

    def test_the_group_or_plan_of_another_group_is_not_found(self):
        stranger = create_regular_user(email="plan-count-stranger@test.com")
        other_group = create_user_group(name="Gard plan", geo_zones=[self.nimes])
        other_group.feature_flags = [FeatureFlag.PLAN_DE_CONTROLE]
        other_group.save()
        add_user_to_group(stranger, other_group)
        self.authenticate_user(stranger)

        self.assertEqual(self.count().status_code, 404)

        self.authenticate_user(self.writer)
        other_plan = self.create_plan(user_group=self.create_other_group())
        response = self.count(plan_uuid=other_plan["uuid"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("controlPlanUuid", response.json())

    def test_a_closed_plan_conflicts(self):
        self.client.post(f"{PLAN_URL}{self.plan['uuid']}/close/")

        self.assertEqual(self.count().status_code, 409)

    def test_a_timeout_is_a_503(self):
        with mock.patch(
            "core.services.control_plan._collect_candidates",
            side_effect=OperationalError(
                "canceling statement due to statement timeout"
            ),
        ):
            response = self.count()

        self.assertEqual(response.status_code, 503)

    def test_super_admin_plan_actions_are_not_logged(self):
        super_admin = create_user(
            email="plan-count-super@test.com", user_role=UserRole.SUPER_ADMIN
        )
        self.authenticate_user(super_admin)
        scope = {HEADER_NAME: str(self.group.uuid)}

        response = self.client.post(
            f"{PLAN_URL}eligible-count/",
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str(self.montpellier.uuid),
                "controlPlanUuid": self.plan["uuid"],
                "criteria": self.criteria(),
            },
            format="json",
            **scope,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["eligibleParcelsCount"], 4)

        response = self.client.post(f"{PLAN_URL}{self.plan['uuid']}/close/", **scope)
        self.assertEqual(response.status_code, 200, response.content)

        self.assertFalse(UserActionLog.objects.exists())


class ControlPlanValidationTests(ControlPlanTestCase):
    def test_validation_sets_the_current_detections_to_control(self):
        parcel = self.make_parcel()
        detection_object, (old, current) = self.make_object(
            parcel,
            detections=[
                {"tile_set": self.ts_2021},
                {
                    "tile_set": self.ts_2024,
                    "validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED,
                },
            ],
        )
        waiting = self.make_parcel()
        self.make_object(
            waiting,
            zones=("b",),
            detections=[{"tile_set": self.ts_2021}, {"tile_set": self.ts_2024}],
        )
        before = current.detection_data.updated_at

        with mock.patch(
            "core.services.control_plan.invalidate_count_caches"
        ) as invalidate, self.captureOnCommitCallbacks(execute=True):
            # same counts, both seen since 2021: the cadastral order puts `parcel` first
            plan, result = self.plan_and_validate(parcels_count=1)

        self.assertEqual(
            result,
            {"plannedParcelsCount": 1, "switchedObjectsCount": 1, "skippedParcels": []},
        )
        invalidate.assert_called()

        current_data = DetectionData.objects.get(id=current.detection_data_id)
        self.assertEqual(
            current_data.detection_control_status, DetectionControlStatus.TO_CONTROL
        )
        self.assertEqual(
            current_data.detection_validation_status, DetectionValidationStatus.SUSPECT
        )
        self.assertEqual(current_data.user_last_update, self.writer)
        self.assertGreater(current_data.updated_at, before)
        history = current_data.history.order_by("-history_date", "-history_id").first()
        self.assertEqual(
            history.history_change_reason, CONTROL_PLAN_HISTORY_CHANGE_REASON
        )
        self.assertEqual(history.history_user, self.writer)

        old_data = DetectionData.objects.get(id=old.detection_data_id)
        self.assertEqual(
            old_data.detection_control_status, DetectionControlStatus.NOT_CONTROLLED
        )

        planned = ControlPlanParcel.objects.get(control_plan__uuid=plan["uuid"])
        self.assertEqual(planned.parcel, parcel)
        self.assertEqual(
            list(
                planned.control_plan_parcel_objects.values_list(
                    "detection_object_id", "previous_validation_status"
                )
            ),
            [(detection_object.id, DetectionValidationStatus.DETECTED_NOT_VERIFIED)],
        )
        # the waiting list is dropped: a next wave may propose it
        self.assertFalse(ControlPlanParcel.objects.filter(parcel=waiting).exists())

        response = self.client.get(f"{PLAN_URL}{plan['uuid']}/")
        self.assertIsNone(response.json()["draftWave"])
        self.assertEqual(response.json()["validatedWavesCount"], 1)
        last_wave = response.json()["lastValidatedWave"]
        self.assertEqual(last_wave["controlPlanWaveStatus"], "VALIDATED")
        self.assertEqual(last_wave["parcelsCount"], 1)
        self.assertEqual(
            last_wave["criteria"]["customZoneGroups"],
            [[str(self.zone_a.uuid)], [str(self.zone_b.uuid)]],
        )

    def test_an_object_controlled_meanwhile_is_skipped_and_never_downgraded(self):
        parcel = self.make_parcel()
        _, (detection,) = self.make_object(parcel)
        self.make_object(self.make_parcel())
        plan = self.create_plan()
        wave = self.create_wave(plan["uuid"]).json()

        detection.detection_data.detection_control_status = (
            DetectionControlStatus.CONTROLLED_FIELD
        )
        detection.detection_data.save()

        response = self.client.post(f"{WAVE_URL}{wave['uuid']}/validate/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plannedParcelsCount"], 1)
        self.assertEqual(
            response.json()["skippedParcels"],
            [
                {
                    "idParcellaire": parcel.id_parcellaire,
                    "communeName": self.montpellier.name,
                }
            ],
        )
        detection.detection_data.refresh_from_db()
        self.assertEqual(
            detection.detection_data.detection_control_status,
            DetectionControlStatus.CONTROLLED_FIELD,
        )

    def test_a_validation_planning_nothing_conflicts(self):
        parcel = self.make_parcel()
        _, (detection,) = self.make_object(parcel)
        plan = self.create_plan()
        wave = self.create_wave(plan["uuid"]).json()
        detection.detection_data.detection_control_status = (
            DetectionControlStatus.CONTROLLED_FIELD
        )
        detection.detection_data.save()

        response = self.client.post(f"{WAVE_URL}{wave['uuid']}/validate/")

        self.assertEqual(response.status_code, 409)
        # the draft stays, and the plan can still be deleted
        self.assertEqual(
            ControlPlanWave.objects.get(uuid=wave["uuid"]).control_plan_wave_status,
            "DRAFT",
        )
        self.assertEqual(
            self.client.delete(f"{PLAN_URL}{plan['uuid']}/").status_code, 204
        )

    def test_objects_the_caller_cannot_edit_are_left_out(self):
        locked_parcel = self.make_parcel()
        _, (locked,) = self.make_object(locked_parcel)
        _, (editable,) = self.make_object(self.make_parcel())
        plan = self.create_plan()
        wave = self.create_wave(plan["uuid"]).json()

        with mock.patch.object(
            DetectionPermission,
            "writable_detections",
            lambda _, detections: detections.exclude(id=locked.id),
        ):
            response = self.client.post(f"{WAVE_URL}{wave['uuid']}/validate/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["plannedParcelsCount"], 1)
        self.assertEqual(
            [row["idParcellaire"] for row in response.json()["skippedParcels"]],
            [locked_parcel.id_parcellaire],
        )
        for detection, control in (
            (locked, DetectionControlStatus.NOT_CONTROLLED),
            (editable, DetectionControlStatus.TO_CONTROL),
        ):
            detection.detection_data.refresh_from_db()
            self.assertEqual(detection.detection_data.detection_control_status, control)

    def test_a_wave_is_validated_once(self):
        parcel = self.make_parcel()
        self.make_object(parcel)
        plan = self.create_plan()
        wave = self.create_wave(plan["uuid"]).json()

        self.assertEqual(
            self.client.post(f"{WAVE_URL}{wave['uuid']}/validate/").status_code, 200
        )
        self.assertEqual(
            self.client.post(f"{WAVE_URL}{wave['uuid']}/validate/").status_code, 409
        )

    def test_a_next_wave_skips_the_planned_parcels(self):
        planned = self.make_parcel()
        self.make_object(planned)
        plan, _ = self.plan_and_validate()
        later = self.make_parcel()
        self.make_object(later)

        response = self.create_wave(plan["uuid"])

        self.assertEqual(response.json()["number"], 2)
        self.assertEqual(self.proposed_parcel_ids(plan["uuid"]), [later.id_parcellaire])


class ControlPlanFollowUpTests(ControlPlanTestCase):
    def setUp(self):
        super().setUp()
        self.parcel = self.make_parcel()
        _, (self.detection,) = self.make_object(
            self.parcel,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        self.plan, _ = self.plan_and_validate()

    def _set_control(self, control):
        data = self.detection.detection_data
        data.refresh_from_db()
        data.detection_control_status = control
        data.save()

    def _counters(self):
        return self.client.get(f"{PLAN_URL}{self.plan['uuid']}/").json()["counters"]

    def test_follow_up_states(self):
        self.assertEqual(
            self._counters(),
            {
                "planned": 1,
                "toControl": 1,
                "controlled": 0,
                "released": 0,
                "removed": 0,
                "excluded": 0,
            },
        )
        self.assertEqual(
            self.section(self.plan["uuid"], "PLANNED")[0]["followUpStatus"],
            "TO_CONTROL",
        )

        self._set_control(DetectionControlStatus.CONTROLLED_FIELD)
        self.assertEqual(self._counters()["controlled"], 1)
        self.assertEqual(
            len(
                self.section(self.plan["uuid"], "PLANNED", followUpStatus="CONTROLLED")
            ),
            1,
        )
        self.assertEqual(
            self.section(self.plan["uuid"], "PLANNED", followUpStatus="TO_CONTROL"), []
        )

        self._set_control(DetectionControlStatus.NOT_CONTROLLED)
        self.assertEqual(self._counters()["released"], 1)

    def test_planned_parcels_list_their_objects_as_they_are_now(self):
        (row,) = self.section(self.plan["uuid"], "PLANNED")
        (planned_object,) = row["objects"]
        self.assertEqual(
            planned_object["uuid"], str(self.detection.detection_object.uuid)
        )
        self.assertEqual(planned_object["detectionUuid"], str(self.detection.uuid))
        self.assertEqual(planned_object["controlStatus"], "TO_CONTROL")
        self.assertEqual(planned_object["validationStatus"], "SUSPECT")
        self.assertTrue(planned_object["isNew"])
        self.assertEqual(planned_object["objectType"]["name"], "Cabane plan")

        # treated, it stays on its parcel: the follow-up shows it
        self._set_control(DetectionControlStatus.CONTROLLED_FIELD)
        (row,) = self.section(self.plan["uuid"], "PLANNED")
        self.assertEqual(
            [obj["controlStatus"] for obj in row["objects"]], ["CONTROLLED_FIELD"]
        )

    def test_removal_undoes_what_the_plan_did(self):
        row = self.section(self.plan["uuid"], "PLANNED")[0]

        response = self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["controlPlanParcelStatus"], "REMOVED")
        data = DetectionData.objects.get(id=self.detection.detection_data_id)
        self.assertEqual(
            data.detection_control_status, DetectionControlStatus.NOT_CONTROLLED
        )
        self.assertEqual(
            data.detection_validation_status,
            DetectionValidationStatus.DETECTED_NOT_VERIFIED,
        )
        self.assertEqual(
            data.history.order_by("-history_date", "-history_id")
            .first()
            .history_change_reason,
            CONTROL_PLAN_HISTORY_CHANGE_REASON,
        )
        self.assertEqual(self._counters()["removed"], 1)

    def test_removal_leaves_a_controlled_object_alone(self):
        self._set_control(DetectionControlStatus.CONTROLLED_FIELD)
        row = self.section(self.plan["uuid"], "PLANNED")[0]

        self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")

        data = DetectionData.objects.get(id=self.detection.detection_data_id)
        self.assertEqual(
            data.detection_control_status, DetectionControlStatus.CONTROLLED_FIELD
        )

    def test_a_closed_plan_keeps_its_parcels(self):
        row = self.section(self.plan["uuid"], "PLANNED")[0]
        self.client.post(f"{PLAN_URL}{self.plan['uuid']}/close/")

        response = self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")

        self.assertEqual(response.status_code, 409)
        data = DetectionData.objects.get(id=self.detection.detection_data_id)
        self.assertEqual(
            data.detection_control_status, DetectionControlStatus.TO_CONTROL
        )

    def test_out_of_plan_lists_the_objects_set_to_control_by_hand(self):
        by_hand = self.make_parcel()
        detection_object, _ = self.make_object(
            by_hand, detections=[{"control": DetectionControlStatus.TO_CONTROL}]
        )

        response = self.client.get(f"{PLAN_URL}{self.plan['uuid']}/out-of-plan/")

        self.assertEqual(response.status_code, 200)
        rows = response.json()["results"]
        self.assertEqual(
            [row["idParcellaire"] for row in rows], [by_hand.id_parcellaire]
        )
        self.assertEqual(rows[0]["detectionObjectUuids"], [str(detection_object.uuid)])

    def test_preview(self):
        # previews match the tile sets by zone geometry, and the Hérault of the fixtures
        # stops west of Montpellier
        self.ts_2024.geo_zones.add(self.montpellier)
        row = self.section(self.plan["uuid"], "PLANNED")[0]

        response = self.client.get(f"{PARCEL_URL}{row['uuid']}/preview/")

        self.assertEqual(response.status_code, 200)
        preview = response.json()
        self.assertEqual(preview["parcelGeometry"]["type"], "Polygon")
        self.assertEqual(len(preview["bounds"]), 4)
        self.assertEqual(
            [obj["detectionControlStatus"] for obj in preview["detectionObjects"]],
            ["TO_CONTROL"],
        )
        self.assertTrue(preview["tileSetPreviews"])

    def test_the_preview_draws_only_the_objects_of_the_row(self):
        self.ts_2024.geo_zones.add(self.montpellier)
        # on the planned parcel, after the validation: a type the plan left out, an object
        # outside the zones
        self.make_object(self.parcel, object_type=self.piscine)
        self.make_object(self.parcel, zones=())
        row = self.section(self.plan["uuid"], "PLANNED")[0]

        preview = self.client.get(f"{PARCEL_URL}{row['uuid']}/preview/").json()

        listed = set(row["detectionObjectUuids"])
        self.assertEqual(len(listed), 1)
        self.assertEqual({obj["uuid"] for obj in preview["detectionObjects"]}, listed)
        for tile_set_preview in preview["tileSetPreviews"]:
            self.assertLessEqual(
                {obj["uuid"] for obj in tile_set_preview["detectionObjects"]}, listed
            )

    def test_out_of_plan_ignores_the_objects_outside_the_zones(self):
        drawn_outside = self.make_parcel()
        self.make_object(
            drawn_outside,
            zones=(),
            detections=[
                {
                    "control": DetectionControlStatus.TO_CONTROL,
                    "source": DetectionSource.INTERFACE_DRAWN,
                }
            ],
        )

        response = self.client.get(f"{PLAN_URL}{self.plan['uuid']}/out-of-plan/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])

    def test_each_preview_year_shows_its_own_detections(self):
        self.ts_2021.geo_zones.add(self.montpellier)
        self.ts_2024.geo_zones.add(self.montpellier)
        parcel = self.make_parcel()
        x, y = parcel.geometry.centroid.coords
        self.make_object(
            parcel,
            detections=[
                {"tile_set": self.ts_2021, "geometry": Point(x, y, srid=SRID)},
                {"tile_set": self.ts_2024, "geometry": Point(x + 0.0001, y, srid=SRID)},
            ],
        )
        # a second wave of the plan proposes it
        wave = self.create_wave(self.plan["uuid"])
        self.assertEqual(wave.status_code, 201, wave.content)
        row = self.section(self.plan["uuid"], "PROPOSED")[0]

        preview = self.client.get(f"{PARCEL_URL}{row['uuid']}/preview/").json()

        by_year = {
            tile_set_preview["tileSet"]["name"]: [
                obj["geometry"]["coordinates"]
                for obj in tile_set_preview["detectionObjects"]
            ]
            for tile_set_preview in preview["tileSetPreviews"]
        }
        ((x_2021, _),) = by_year[self.ts_2021.name]
        ((x_2024, _),) = by_year[self.ts_2024.name]
        self.assertAlmostEqual(x_2021, x)
        self.assertAlmostEqual(x_2024, x + 0.0001)

    def test_a_deleted_parcel_keeps_its_line_in_the_plan(self):
        self.parcel.delete()

        rows = self.section(self.plan["uuid"], "PLANNED")

        self.assertIsNone(rows[0]["parcelUuid"])
        self.assertEqual(rows[0]["idParcellaire"], self.parcel.id_parcellaire)

    def test_closing_keeps_the_statuses(self):
        self.client.post(f"{PLAN_URL}{self.plan['uuid']}/close/")

        data = DetectionData.objects.get(id=self.detection.detection_data_id)
        self.assertEqual(
            data.detection_control_status, DetectionControlStatus.TO_CONTROL
        )


class ControlPlanOptionsTests(ControlPlanTestCase):
    def test_criteria_options(self):
        self.authenticate_user(self.writer)

        response = self.client.get(
            f"{PLAN_URL}criteria-options/?userGroupUuid={self.group.uuid}"
        )

        self.assertEqual(response.status_code, 200)
        options = response.json()
        self.assertEqual(
            {object_type["name"] for object_type in options["objectTypes"]},
            {self.cabane.name, self.piscine.name},
        )
        self.assertEqual(
            [
                (group["name"], group["customZoneUuids"])
                for group in options["customZoneGroups"]
            ],
            [
                ("Zone naturelle plan", [str(self.zone_b.uuid)]),
                ("Zones agricoles plan", [str(self.zone_a.uuid)]),
            ],
        )

    def test_a_zone_group_carries_its_category_description(self):
        category = self.zone_a.geo_custom_zone_category
        category.description = "  Aléa inondation fort du PPRI.  "
        category.save()
        self.zone_a.description = "Ignorée : la catégorie l'emporte"
        self.zone_a.save()
        self.zone_b.description = "Espace naturel sensible"
        self.zone_b.save()
        self.authenticate_user(self.writer)

        options = self.client.get(
            f"{PLAN_URL}criteria-options/?userGroupUuid={self.group.uuid}"
        ).json()

        self.assertEqual(
            {
                group["name"]: group["description"]
                for group in options["customZoneGroups"]
            },
            {
                "Zone naturelle plan": "Espace naturel sensible",
                "Zones agricoles plan": "Aléa inondation fort du PPRI.",
            },
        )

    def _join_a_group_with_boats(self):
        bateau, category = create_object_type_with_category(
            object_type_name="Bateau plan", category_name="Littoral plan"
        )
        other_group = create_user_group(name="DDTM 30 plan", geo_zones=[self.herault])
        other_group.object_type_categories.add(category)
        add_user_to_group(self.writer, other_group)
        return bateau

    def test_object_types_are_those_of_the_plan_group(self):
        bateau = self._join_a_group_with_boats()
        plan = self.create_plan()

        options = self.client.get(
            f"{PLAN_URL}criteria-options/?userGroupUuid={self.group.uuid}"
        )
        self.assertNotIn(
            bateau.name,
            {object_type["name"] for object_type in options.json()["objectTypes"]},
        )

        response = self.create_wave(plan["uuid"], objectTypesUuids=[str(bateau.uuid)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("objectTypesUuids", response.json()["criteria"])

    def test_a_group_without_categories_offers_the_caller_types(self):
        bateau = self._join_a_group_with_boats()
        self.group.object_type_categories.clear()
        self.authenticate_user(self.writer)

        options = self.client.get(
            f"{PLAN_URL}criteria-options/?userGroupUuid={self.group.uuid}"
        )

        self.assertEqual(
            [object_type["name"] for object_type in options.json()["objectTypes"]],
            [bateau.name],
        )

    def test_criteria_options_need_a_group_of_the_caller(self):
        self.authenticate_user(self.writer)

        self.assertEqual(
            self.client.get(f"{PLAN_URL}criteria-options/").status_code, 400
        )
        self.assertEqual(
            self.client.get(
                f"{PLAN_URL}criteria-options/?userGroupUuid={uuid4()}"
            ).status_code,
            404,
        )

    def test_no_default_collectivity_for_a_ddtm_of_a_department(self):
        self.authenticate_user(self.writer)

        options = self.client.get(
            f"{PLAN_URL}criteria-options/?userGroupUuid={self.group.uuid}"
        ).json()

        self.assertIsNone(options["defaultCollectivity"])
        self.assertFalse(options["singleCollectivity"])

    def test_the_single_commune_of_a_group(self):
        commune_group = create_user_group(
            name="Commune plan", geo_zones=[self.montpellier]
        )
        communes_group = create_user_group(
            name="Communes plan", geo_zones=[self.montpellier, self.beziers]
        )

        self.assertEqual(
            ControlPlanService.single_commune(commune_group),
            {
                "uuid": self.montpellier.uuid,
                "name": self.montpellier.name,
                "code": self.montpellier.iso_code,
            },
        )
        self.assertIsNone(ControlPlanService.single_commune(communes_group))
        # even a DDTM: there is nothing else to pick
        commune_group.user_group_type = UserGroupType.DDTM
        commune_group.save()
        self.assertEqual(
            ControlPlanService.default_collectivity(commune_group)["uuid"],
            self.montpellier.uuid,
        )

    def test_default_collectivity_of_a_collectivity_group(self):
        epci = create_montpellier_mediterranee_epci(department=self.herault)
        communes_group = create_user_group(
            name="Communes plan", geo_zones=[self.montpellier, self.beziers]
        )
        epci_group = create_user_group(name="EPCI plan", geo_zones=[epci])
        for group in (communes_group, epci_group):
            group.user_group_type = UserGroupType.COLLECTIVITY
            group.save()

        self.assertIsNone(ControlPlanService.default_collectivity(communes_group))
        self.assertEqual(
            ControlPlanService.default_collectivity(epci_group),
            {
                "uuid": epci.uuid,
                "name": epci.name,
                "code": epci.siren_code,
                "geo_zone_type": "EPCI",
                "active_control_plan": None,
            },
        )

    def test_collectivities_of_the_territory_with_their_running_plan(self):
        epci = create_montpellier_mediterranee_epci(
            department=self.herault, communes=[self.montpellier]
        )
        plan = self.create_plan(name=None)
        url = f"{PLAN_URL}collectivities/?userGroupUuid={self.group.uuid}"

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()
        # EPCIs first, then the communes, never another department's
        self.assertEqual(rows[0]["uuid"], str(epci.uuid))
        self.assertEqual(rows[0]["geoZoneType"], "EPCI")
        self.assertNotIn(str(self.nimes.uuid), [row["uuid"] for row in rows])
        by_uuid = {row["uuid"]: row for row in rows}
        self.assertEqual(
            by_uuid[str(self.montpellier.uuid)]["activeControlPlan"],
            {"uuid": plan["uuid"], "name": plan["name"]},
        )
        self.assertIsNone(by_uuid[str(self.beziers.uuid)]["activeControlPlan"])

        for q in ("bez", "BÉZ", self.beziers.iso_code):
            names = [
                row["name"]
                for row in self.client.get(
                    f"{PLAN_URL}collectivities/",
                    {"userGroupUuid": str(self.group.uuid), "q": q},
                ).json()
            ]
            self.assertIn("Béziers", names, q)
            self.assertNotIn("Montpellier", names, q)

        (row,) = self.client.get(
            f"{PLAN_URL}collectivities/",
            {
                "userGroupUuid": str(self.group.uuid),
                "collectivityUuid": str(self.beziers.uuid),
            },
        ).json()
        self.assertEqual(row["name"], "Béziers")

        self.assertEqual(self.client.get(f"{PLAN_URL}collectivities/").status_code, 400)

    def test_prerequisites(self):
        unverified = self.make_parcel()
        self.make_object(
            unverified,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        # an object without parcel never enters a plan: left out of the count
        self.make_object(
            None,
            commune=self.montpellier,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        self.authenticate_user(self.writer)

        response = self.client.get(
            f"{PLAN_URL}prerequisites/", {"userGroupUuid": str(self.group.uuid)}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"customZonesCount": 2, "unverifiedObjectsCount": 1},
        )

    def test_prerequisites_count_only_the_objects_in_the_zones(self):
        self.make_object(
            self.make_parcel(),
            zones=(),
            detections=[
                {
                    "validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED,
                    "source": DetectionSource.INTERFACE_DRAWN,
                }
            ],
        )
        self.authenticate_user(self.writer)

        response = self.client.get(
            f"{PLAN_URL}prerequisites/", {"userGroupUuid": str(self.group.uuid)}
        )

        self.assertEqual(response.json()["unverifiedObjectsCount"], 0)

    def test_prerequisites_of_a_group_without_active_zones(self):
        self.zone_a.geo_custom_zone_status = GeoCustomZoneStatus.INACTIVE
        self.zone_a.save()
        self.group.geo_custom_zones.remove(self.zone_b)
        self.authenticate_user(self.writer)

        response = self.client.get(
            f"{PLAN_URL}prerequisites/", {"userGroupUuid": str(self.group.uuid)}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["customZonesCount"], 0)

    def test_the_flag_is_offered_to_the_user_groups(self):
        self.assertIn(
            (FeatureFlag.PLAN_DE_CONTROLE, "Plan de contrôle"), FeatureFlag.choices
        )


class ControlPlanSideEffectsTests(ControlPlanTestCase):
    def test_activity_statistics_ignore_the_plan_switches(self):
        parcel = self.make_parcel()
        _, (detection,) = self.make_object(parcel)
        since = timezone.now() - timedelta(days=1)
        self.plan_and_validate()

        data = DetectionData.objects.get(id=detection.detection_data_id)
        data.set_detection_control_status(DetectionControlStatus.CONTROLLED_FIELD)
        data._history_user = self.writer
        data.save()

        transitions = DdtmActivityService._control_status_transitions(
            [self.writer.id], since
        )

        self.assertEqual(
            [status for _, _, status, _ in transitions],
            [DetectionControlStatus.CONTROLLED_FIELD],
        )

    def test_cleaning_detections_drops_their_plan_objects(self):
        cleaned_tile_set = create_tile_set(
            name="Hérault 2024 bis", date=date(2024, 7, 1)
        )
        cleaned_tile_set.geo_zones.add(self.herault)
        parcel = self.make_parcel()
        detection_object, _ = self.make_object(
            parcel, detections=[{"tile_set": cleaned_tile_set}]
        )
        self.plan_and_validate()
        self.assertTrue(
            ControlPlanParcelObject.objects.filter(
                detection_object=detection_object
            ).exists()
        )

        call_command("clean_detections", tile_set_id=cleaned_tile_set.id)
        # deferred foreign keys are checked at commit, which a test never reaches
        connection.check_constraints()

        self.assertFalse(
            ControlPlanParcelObject.objects.filter(
                detection_object_id=detection_object.id
            ).exists()
        )


class ControlPlanObjectSheetTests(ControlPlanTestCase):
    """The plan section of an object's sheet on the map, and the parcel it adds by hand."""

    STATUS_URL = f"{PLAN_URL}object-status/"

    def setUp(self):
        super().setUp()
        self.planned_parcel = self.make_parcel()
        self.planned_object, _ = self.make_object(self.planned_parcel)

    def status(self, detection_object, user=None):
        self.authenticate_user(user or self.writer)
        response = self.client.get(
            self.STATUS_URL, {"detectionObjectUuid": str(detection_object.uuid)}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def state(self, detection_object, user=None):
        (status,) = self.status(detection_object, user)
        return status["state"]

    def add(self, plan_uuid, parcel, user=None):
        self.authenticate_user(user or self.writer)
        return self.client.post(
            f"{PLAN_URL}{plan_uuid}/add-parcel/",
            {"parcelUuid": str(parcel.uuid)},
            format="json",
        )

    def data_of(self, detection):
        return DetectionData.objects.get(id=detection.detection_data_id)

    def test_access(self):
        params = {"detectionObjectUuid": str(self.planned_object.uuid)}
        self.assertEqual(self.client.get(self.STATUS_URL, params).status_code, 401)

        outsider = create_regular_user(email="plan-outsider@test.com")
        add_user_to_group(
            outsider, create_user_group(name="Sans flag", geo_zones=[self.herault])
        )
        self.authenticate_user(outsider)
        self.assertEqual(self.client.get(self.STATUS_URL, params).status_code, 403)

        self.authenticate_user(self.writer)
        self.assertEqual(self.client.get(self.STATUS_URL).status_code, 400)
        for unknown in ("not-a-uuid", str(uuid4())):
            self.assertEqual(
                self.client.get(
                    self.STATUS_URL, {"detectionObjectUuid": unknown}
                ).status_code,
                404,
            )

    def test_without_a_plan(self):
        (status,) = self.status(self.planned_object)

        self.assertEqual(status["state"], "NO_PLAN")
        self.assertIsNone(status["controlPlan"])
        self.assertTrue(status["canEdit"])
        self.assertEqual(status["userGroup"]["uuid"], str(self.group.uuid))
        self.assertFalse(self.status(self.planned_object, self.reader)[0]["canEdit"])

    def test_one_status_per_group_whose_territory_holds_the_object(self):
        other_group = self.create_other_group()
        plan, _ = self.plan_and_validate(user_group=other_group)

        statuses = self.status(self.planned_object)

        self.assertEqual(
            [
                (status["userGroup"]["name"], status["state"], status["controlPlan"])
                for status in statuses
            ],
            [
                (
                    "Commune plan",
                    "OBJECT_IN_PLAN",
                    {
                        "uuid": plan["uuid"],
                        "name": plan["name"],
                        "collectivity": plan["collectivity"],
                    },
                ),
                ("DDTM 34 plan", "NO_PLAN", None),
            ],
        )
        # where a new plan would run
        self.assertEqual(statuses[1]["commune"]["uuid"], str(self.montpellier.uuid))

        outside, _ = self.make_object(self.make_parcel(commune=self.nimes))
        self.assertEqual(self.status(outside), [])

    def test_one_status_per_plan_covering_the_parcel(self):
        epci = create_montpellier_mediterranee_epci(
            department=self.herault, communes=[self.montpellier]
        )
        on_epci, _ = self.plan_and_validate(collectivity=epci)
        on_beziers = self.create_plan(collectivity=self.beziers)

        statuses = self.status(self.planned_object)

        self.assertEqual(
            [(status["controlPlan"]["uuid"], status["state"]) for status in statuses],
            [(on_epci["uuid"], "OBJECT_IN_PLAN")],
        )

        on_commune = self.create_plan()
        self.assertEqual(
            [
                status["controlPlan"]["uuid"]
                for status in self.status(self.planned_object)
            ],
            [on_commune["uuid"], on_epci["uuid"]],
        )
        beziers_parcel = self.make_parcel(commune=self.beziers)
        self.make_object(beziers_parcel)
        response = self.add(on_epci["uuid"], beziers_parcel)
        self.assertEqual(response.status_code, 400)
        self.assertIn("parcelUuid", response.json())
        self.assertNotEqual(on_beziers["uuid"], on_epci["uuid"])

    def test_a_plan_in_preparation_takes_no_parcel_by_hand(self):
        plan = self.create_plan()

        self.assertEqual(self.state(self.planned_object), "IN_PREPARATION")
        self.assertEqual(self.add(plan["uuid"], self.planned_parcel).status_code, 409)

    def test_an_object_of_the_plan_and_an_object_on_a_parcel_of_the_plan(self):
        plan, _ = self.plan_and_validate()
        detected_since, _ = self.make_object(self.planned_parcel)

        (status,) = self.status(self.planned_object)

        self.assertEqual(status["state"], "OBJECT_IN_PLAN")
        self.assertEqual(status["controlPlan"]["uuid"], plan["uuid"])
        self.assertEqual(self.state(detected_since), "PARCEL_IN_PLAN")
        self.assertEqual(self.add(plan["uuid"], self.planned_parcel).status_code, 409)

    def test_adding_a_parcel_by_hand(self):
        plan, _ = self.plan_and_validate()
        parcel = self.make_parcel()
        # outside the zones à enjeux: the agent picked the parcel
        detection_object, (detection,) = self.make_object(
            parcel,
            zones=(),
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        self.make_object(parcel, object_type=self.piscine, zones=("b",))
        # left as they are
        legitimate, (legitimate_detection,) = self.make_object(
            parcel, detections=[{"validation": DetectionValidationStatus.LEGITIMATE}]
        )
        self.make_object(
            parcel,
            detections=[{"prescription": DetectionPrescriptionStatus.PRESCRIBED}],
        )
        self.make_object(parcel, detections=[{"score": 0.1}])

        (status,) = self.status(detection_object)
        self.assertEqual(status["state"], "ADDABLE")
        self.assertEqual(status["plannableObjectsCount"], 2)

        response = self.add(plan["uuid"], parcel)

        self.assertEqual(response.status_code, 201, response.content)
        row = response.json()
        self.assertEqual(row["controlPlanParcelStatus"], "PLANNED")
        self.assertIsNone(row["waveNumber"])
        self.assertEqual(row["objectsCount"], 2)
        self.assertEqual(row["zoneNames"], ["Zone naturelle plan"])
        self.assertEqual(row["followUpStatus"], "TO_CONTROL")

        data = self.data_of(detection)
        self.assertEqual(
            data.detection_control_status, DetectionControlStatus.TO_CONTROL
        )
        self.assertEqual(
            data.detection_validation_status, DetectionValidationStatus.SUSPECT
        )
        self.assertEqual(data.user_last_update, self.writer)
        self.assertEqual(
            data.history.order_by("-history_date", "-history_id")
            .first()
            .history_change_reason,
            CONTROL_PLAN_HISTORY_CHANGE_REASON,
        )
        self.assertEqual(
            self.data_of(legitimate_detection).detection_control_status,
            DetectionControlStatus.NOT_CONTROLLED,
        )

        self.assertEqual(self.state(detection_object), "OBJECT_IN_PLAN")
        self.assertEqual(self.state(legitimate), "PARCEL_IN_PLAN")
        # after the parcels of the waves
        self.assertEqual(
            self.proposed_parcel_ids(plan["uuid"], "PLANNED"),
            [self.planned_parcel.id_parcellaire, parcel.id_parcellaire],
        )
        counters = self.client.get(f"{PLAN_URL}{plan['uuid']}/").json()["counters"]
        self.assertEqual((counters["planned"], counters["toControl"]), (2, 2))

    def test_a_parcel_added_by_hand_is_removed_then_added_again(self):
        plan, _ = self.plan_and_validate()
        parcel = self.make_parcel()
        detection_object, (detection,) = self.make_object(
            parcel,
            detections=[
                {"validation": DetectionValidationStatus.DETECTED_NOT_VERIFIED}
            ],
        )
        row = self.add(plan["uuid"], parcel).json()

        response = self.client.post(f"{PARCEL_URL}{row['uuid']}/remove/")

        self.assertEqual(response.status_code, 200, response.content)
        data = self.data_of(detection)
        self.assertEqual(
            (data.detection_control_status, data.detection_validation_status),
            (
                DetectionControlStatus.NOT_CONTROLLED,
                DetectionValidationStatus.DETECTED_NOT_VERIFIED,
            ),
        )
        self.assertEqual(self.state(detection_object), "ADDABLE")

        self.assertEqual(self.add(plan["uuid"], parcel).status_code, 201)
        self.assertEqual(self.section(plan["uuid"], "REMOVED"), [])
        self.assertEqual(self.state(detection_object), "OBJECT_IN_PLAN")

    def test_a_parcel_of_the_next_wave_is_planned_at_once(self):
        plan, _ = self.plan_and_validate()
        proposed, excluded = self.make_parcel(), self.make_parcel()
        self.make_object(proposed)
        self.make_object(excluded)
        self.assertEqual(self.create_wave(plan["uuid"]).status_code, 201)
        (excluded_row,) = [
            row
            for row in self.section(plan["uuid"], "PROPOSED")
            if row["idParcellaire"] == excluded.id_parcellaire
        ]
        self.client.post(f"{PARCEL_URL}{excluded_row['uuid']}/exclude/")

        for parcel in (proposed, excluded):
            self.assertEqual(self.add(plan["uuid"], parcel).status_code, 201)

        self.assertEqual(self.proposed_parcel_ids(plan["uuid"]), [])
        self.assertEqual(self.section(plan["uuid"], "EXCLUDED"), [])
        self.assertEqual(
            self.proposed_parcel_ids(plan["uuid"], "PLANNED"),
            [
                self.planned_parcel.id_parcellaire,
                proposed.id_parcellaire,
                excluded.id_parcellaire,
            ],
        )

    def test_a_parcel_with_nothing_to_control(self):
        plan, _ = self.plan_and_validate()
        parcel = self.make_parcel()
        controlled, _ = self.make_object(
            parcel, detections=[{"control": DetectionControlStatus.CONTROLLED_FIELD}]
        )
        without_parcel, _ = self.make_object(None)

        self.assertEqual(self.state(controlled), "NOTHING_TO_CONTROL")
        self.assertEqual(self.add(plan["uuid"], parcel).status_code, 409)
        self.assertEqual(self.state(without_parcel), "NO_PARCEL")

    def test_a_reader_sees_but_cannot_add(self):
        plan, _ = self.plan_and_validate()
        parcel = self.make_parcel()
        detection_object, (detection,) = self.make_object(parcel)

        (status,) = self.status(detection_object, self.reader)

        self.assertEqual(status["state"], "ADDABLE")
        self.assertFalse(status["canEdit"])
        self.assertEqual(self.add(plan["uuid"], parcel, self.reader).status_code, 403)
        self.assertEqual(
            self.data_of(detection).detection_control_status,
            DetectionControlStatus.NOT_CONTROLLED,
        )

    def test_a_parcel_outside_the_territory_or_unknown(self):
        plan, _ = self.plan_and_validate()
        outside = self.make_parcel(commune=self.nimes)
        self.make_object(outside)

        self.assertEqual(self.add(plan["uuid"], outside).status_code, 400)
        response = self.client.post(
            f"{PLAN_URL}{plan['uuid']}/add-parcel/",
            {"parcelUuid": str(uuid4())},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_a_closed_plan_takes_no_parcel(self):
        plan, _ = self.plan_and_validate()
        parcel = self.make_parcel()
        detection_object, _ = self.make_object(parcel)
        self.client.post(f"{PLAN_URL}{plan['uuid']}/close/")

        self.assertEqual(self.state(detection_object), "NO_PLAN")
        self.assertEqual(self.add(plan["uuid"], parcel).status_code, 409)
