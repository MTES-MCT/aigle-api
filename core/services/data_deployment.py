from datetime import date
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Q

from core.models.geo_commune import GeoCommune
from core.models.geo_custom_zone import GeoCustomZone
from core.models.geo_department import GeoDepartment
from core.models.geo_epci import GeoEpci
from core.models.geo_zone import GeoZone, GeoZoneType
from core.models.object_type_category import ObjectTypeCategory
from core.models.tile_set import TileSet, TileSetScheme, TileSetStatus, TileSetType
from core.models.user_group import UserGroup, UserGroupType
from core.services.command_async import CommandAsyncService
from core.services.detections_schema import DetectionsSchemaService

S3_TILES_PREFIX = "s3://aigle-tiles/"
TILES_BASE_URL = "https://tiles.aigle.beta.gouv.fr/"

# Per-batch TileSets are the per-year aerial imagery detections are imported onto.
DEPLOYMENT_TILE_SET_TYPE = TileSetType.BACKGROUND
DEPLOYMENT_TILE_SET_MIN_ZOOM = 15
DEPLOYMENT_TILE_SET_MAX_ZOOM = 19
CABANISATION_CATEGORY_NAME = "Cabanisation"
# A batch's src_image_year must be a plausible imagery year to date the TileSet.
MIN_IMAGERY_YEAR = 1900
MAX_IMAGERY_YEAR = 2100


def batch_tiles_url_to_xyz(batch_tiles_url: Optional[str]) -> Optional[str]:
    """s3://aigle-tiles/<path> -> https://tiles.aigle.beta.gouv.fr/<path>/{z}/{x}/{y}.webp"""
    if not batch_tiles_url:
        return None
    path = batch_tiles_url.removeprefix(S3_TILES_PREFIX).strip("/")
    return f"{TILES_BASE_URL}{path}/{{z}}/{{x}}/{{y}}.webp"


def _undeployable_reason(batch: Dict[str, Any]) -> Optional[str]:
    """Why a batch can't get a TileSet (a tiles url and a plausible imagery year), or None."""
    if not batch_tiles_url_to_xyz(batch["batch_tiles_url"]):
        return "missing tiles url"
    year = batch["src_image_year"]
    if year is None:
        return "missing imagery year"
    if not MIN_IMAGERY_YEAR <= year <= MAX_IMAGERY_YEAR:
        return f"imagery year {year} outside {MIN_IMAGERY_YEAR}-{MAX_IMAGERY_YEAR}"
    return None


def _run_command(command_name: str, parameters: Dict[str, Any]) -> Dict[str, str]:
    """Queue one command on the sequential_commands queue, return its trace record."""
    return {
        "command_name": command_name,
        "command_run_uuid": CommandAsyncService.run_command_async(
            command_name=command_name, parameters=parameters
        ),
    }


def _queue_detection_imports(
    batch_tile_sets: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """One import_detections per batch, each scoped to its TileSet + batch id.
    --activate-tile-set flips the TileSet to VISIBLE when the import completes."""
    return [
        _run_command(
            "import_detections",
            {
                "--tile-set-id": bts["tile_set_id"],
                "--batch-id": str(bts["batch_id"]),
                **({"--activate-tile-set": True} if bts["activate"] else {}),
            },
        )
        for bts in batch_tile_sets
    ]


def _queue_overlap_report(geo_zone: GeoZone) -> Dict[str, str]:
    """Queued after the imports it reads: the detections (merged, linked to their zones
    à enjeux, tile set made visible by import_detections) and the zones à enjeux."""
    return _run_command(
        "compute_detection_type_overlaps", {"--geozone-uuid": str(geo_zone.uuid)}
    )


class DataDeploymentService:
    """Deploys a geozone's detections-schema data into the app.

    Two steps run inline (TileSets + UserGroup); the heavy imports are queued on
    the `sequential_commands` Celery queue, which has concurrency 1, so they run
    strictly in enqueue order — custom zones, tiles, parcels, detections (one per
    batch), the detection type overlap report, then sitadel.
    """

    @staticmethod
    def run_deployment(
        geozone_id: int,
        batch_ids: Optional[List[int]] = None,
        zae_layer_ids: Optional[List[int]] = None,
        override_custom_zones: bool = False,
    ) -> Dict[str, Any]:
        """batch_ids / zae_layer_ids restrict the deploy to the selected batches / zae
        layers (None = all of them). Both are intersected with what actually belongs to
        the geozone, so an out-of-scope id is ignored, never deployed.

        override_custom_zones makes the queued import_custom_zones replace the custom
        zones the selected zae layers conflict with instead of failing on them."""
        geo_zone = GeoZone.objects.filter(id=geozone_id).first()
        if geo_zone is None:
            raise ValueError(f"Geozone {geozone_id} not found")

        batches = DetectionsSchemaService.get_batches_by_geozone([geozone_id])
        if batch_ids is not None:
            wanted = set(batch_ids)
            batches = [batch for batch in batches if batch["id"] in wanted]

        return DataDeploymentService._deploy_geozone(
            geo_zone, batches, zae_layer_ids, override_custom_zones
        )

    @staticmethod
    def run_plan_deployment(
        plan_id: int,
        batch_ids: Optional[List[int]] = None,
        zae_layer_ids: Optional[List[int]] = None,
        override_custom_zones: bool = False,
    ) -> Dict[str, Any]:
        """Deploy a plan: same as run_deployment, onto the plan's geozone (see
        resolve_plan_geozone_ids) with the batches of the plan's runs only. batch_ids
        is intersected with them; zae layers are the geozone's department's."""
        plan = DetectionsSchemaService.get_plan(plan_id)
        if plan is None:
            raise ValueError(f"Plan {plan_id} not found")

        runs = DetectionsSchemaService.get_runs_by_plan([plan_id])
        geozone_id = DataDeploymentService.resolve_plan_geozone_ids([plan], runs)[
            plan_id
        ]
        if geozone_id is None:
            raise ValueError(
                f"Plan {plan_id}: no collectivity found for code "
                f'"{plan["geozone_insee_code"]}"'
            )
        geo_zone = GeoZone.objects.get(id=geozone_id)

        batches = DetectionsSchemaService.get_batches_by_plan([plan_id])
        if batch_ids is not None:
            wanted = set(batch_ids)
            batches = [batch for batch in batches if batch["id"] in wanted]

        return {
            "plan_id": plan_id,
            **DataDeploymentService._deploy_geozone(
                geo_zone, batches, zae_layer_ids, override_custom_zones
            ),
        }

    @staticmethod
    def resolve_plan_geozone_ids(
        plans: List[Dict[str, Any]], runs: List[Dict[str, Any]]
    ) -> Dict[int, Optional[int]]:
        """The app geozone of each plan: the geozone of its newest run when it exists
        here (the one its batches are deployed through), else the geozone whose own code
        is the plan's geozone_insee_code (commune iso / epci siren / department insee:
        their lengths never collide), else None — e.g. a zone that only exists in the
        detections schema (data_geozone), or a plan whose runs aren't created yet in an
        environment the code isn't imported in."""
        run_geozone_by_plan: Dict[int, int] = {}
        for run in runs:  # newest first
            if run["geozone_id"] is not None:
                run_geozone_by_plan.setdefault(run["plan_id"], run["geozone_id"])
        existing = set(
            GeoZone.objects.filter(id__in=run_geozone_by_plan.values()).values_list(
                "id", flat=True
            )
        )

        codes = {plan["geozone_insee_code"] for plan in plans} - {None, ""}
        geozone_id_by_code: Dict[str, int] = {}
        for model, field in (
            (GeoDepartment, "insee_code"),
            (GeoEpci, "siren_code"),
            (GeoCommune, "iso_code"),
        ):
            geozone_id_by_code.update(
                model.objects.filter(**{f"{field}__in": codes}).values_list(field, "id")
            )

        resolved: Dict[int, Optional[int]] = {}
        for plan in plans:
            run_geozone_id = run_geozone_by_plan.get(plan["id"])
            resolved[plan["id"]] = (
                run_geozone_id
                if run_geozone_id in existing
                else geozone_id_by_code.get(plan["geozone_insee_code"])
            )
        return resolved

    @staticmethod
    def _deploy_geozone(
        geo_zone: GeoZone,
        batches: List[Dict[str, Any]],
        zae_layer_ids: Optional[List[int]],
        override_custom_zones: bool,
    ) -> Dict[str, Any]:
        # department_code scopes the dept-wide import commands; geozone_code (the zone's
        # own unique insee/iso/siren code) disambiguates the globally-unique TileSet /
        # UserGroup names — commune names repeat across departments in France.
        department_code, geozone_code = DataDeploymentService._resolve_codes(geo_zone)
        # DDTM = state service (department-wide); a single commune/epci is a local collectivity.
        user_group_type = (
            UserGroupType.DDTM
            if geo_zone.geo_zone_type == GeoZoneType.DEPARTMENT
            else UserGroupType.COLLECTIVITY
        )

        cabanisation_category = ObjectTypeCategory.objects.filter(
            name=CABANISATION_CATEGORY_NAME
        ).first()
        if cabanisation_category is None:
            raise ValueError(
                f'ObjectTypeCategory "{CABANISATION_CATEGORY_NAME}" not found'
            )

        # Inline writes are atomic; commands are queued only after they commit, so a
        # rollback can't leave detached Celery tasks pointing at missing TileSets.
        try:
            with transaction.atomic():
                batch_tile_sets, skipped_batches = (
                    DataDeploymentService._create_batch_tile_sets(
                        geo_zone, geozone_code, batches
                    )
                )
                user_group = DataDeploymentService._create_user_group(
                    geo_zone, geozone_code, user_group_type, cabanisation_category
                )
                # A DDTM (state service) oversees the whole department, so ensure a
                # DDTM-level group covers the deployed geozone's department — wiring up
                # the department's DDTM even when only a commune/epci is deployed.
                department = GeoDepartment.objects.filter(
                    insee_code=department_code
                ).first()
                if department is not None:
                    DataDeploymentService._ensure_department_ddtm_group(
                        department, department_code, cabanisation_category
                    )
        except IntegrityError as error:
            # e.g. a TileSet url already owned by another (differently-named) TileSet,
            # or a concurrent run racing the unique name — surface a clean 400, not a 500.
            raise ValueError(f"Deployment conflict: {error}")

        queued_commands = DataDeploymentService._queue_commands(
            geo_zone=geo_zone,
            department_code=department_code,
            batch_tile_sets=batch_tile_sets,
            zae_layer_ids=zae_layer_ids,
            override_custom_zones=override_custom_zones,
        )

        return {
            "geozone_name": geo_zone.name,
            "user_group_name": user_group.name,
            "tile_sets_created": [bts["name"] for bts in batch_tile_sets],
            "skipped_batches": skipped_batches,
            "queued_commands": queued_commands,
        }

    @staticmethod
    def run_batch_deployment(
        geozone_id: int, batch_id: int, year: Optional[int] = None
    ) -> Dict[str, Any]:
        """Deploy a single batch (a new imagery millesime) onto an already-deployed
        geozone: create the batch's TileSet, (re)create the geozone's tiles, queue its
        detections import and the geozone's overlap report, then refresh sitadel for the
        department (building permits gain new millesimes too). create_tile is idempotent, so re-running is safe. The other
        department-wide steps (custom zones, parcels, user group) are year-independent and
        already done by the initial geozone deploy. `year`, see _deploy_batch."""
        geo_zone = GeoZone.objects.filter(id=geozone_id).first()
        if geo_zone is None:
            raise ValueError(f"Geozone {geozone_id} not found")

        batch = next(
            (
                b
                for b in DetectionsSchemaService.get_batches_by_geozone([geozone_id])
                if b["id"] == batch_id
            ),
            None,
        )
        if batch is None:
            raise ValueError(f"Batch {batch_id} not found for geozone {geozone_id}")

        return DataDeploymentService._deploy_batch(geo_zone, batch, year)

    @staticmethod
    def run_batch_deployment_on_geozone(
        geozone_uuid: UUID, batch_id: int, year: Optional[int] = None
    ) -> Dict[str, Any]:
        """Same as run_batch_deployment, onto a collectivity picked by the admin instead
        of the geozone of the batch's run: when the run has none, or to override it."""
        geo_zone = GeoZone.objects.filter(uuid=geozone_uuid).first()
        if geo_zone is None:
            raise ValueError(f"Geozone {geozone_uuid} not found")

        batch = DetectionsSchemaService.get_deployment_batch(batch_id)
        if batch is None:
            raise ValueError(f"Batch {batch_id} not found")

        return DataDeploymentService._deploy_batch(geo_zone, batch, year)

    @staticmethod
    def _deploy_batch(
        geo_zone: GeoZone, batch: Dict[str, Any], year: Optional[int] = None
    ) -> Dict[str, Any]:
        """`year`, given by the admin, replaces the imagery year of the batch's run
        (none, no run at all, or a wrong one): it dates and names the TileSet."""
        if year is not None:
            batch = {**batch, "src_image_year": year}
        reason = _undeployable_reason(batch)
        if reason is not None:
            raise ValueError(
                f'Batch "{batch.get("batch_name")}" cannot be deployed ({reason})'
            )

        department_code, geozone_code = DataDeploymentService._resolve_codes(geo_zone)

        try:
            with transaction.atomic():
                batch_tile_sets, _ = DataDeploymentService._create_batch_tile_sets(
                    geo_zone, geozone_code, [batch]
                )
        except IntegrityError as error:
            raise ValueError(f"Deployment conflict: {error}")

        # create_tile first: detections import onto these tiles, so they must exist.
        # Idempotent (INSERT ... ON CONFLICT (x,y,z) DO NOTHING), so re-deploying a batch
        # never duplicates tiles.
        queued_commands = [
            _run_command("create_tile", {"--geozone-uuid": str(geo_zone.uuid)})
        ]
        queued_commands += _queue_detection_imports(batch_tile_sets)
        queued_commands.append(_queue_overlap_report(geo_zone))
        # --persist-data is mandatory: without it import_sitadel is a dry run.
        queued_commands.append(
            _run_command(
                "import_sitadel",
                {"--department-code": department_code, "--persist-data": True},
            )
        )

        return {
            "geozone_name": geo_zone.name,
            "tile_sets_created": [bts["name"] for bts in batch_tile_sets],
            "queued_commands": queued_commands,
        }

    @staticmethod
    def run_zae_deployment(
        geozone_id: int, zae_id: int, override_custom_zones: bool = False
    ) -> Dict[str, Any]:
        """Deploy a single zae layer (zone à enjeux) for an already-deployed geozone:
        import just that source row as a GeoCustomZone (import_custom_zones --ids), then
        recompute the geozone's overlap report, whose zones à enjeux figures it changes.
        The command resolves the department itself from the row's department_code.

        override_custom_zones replaces the custom zone the layer conflicts with (same
        source row, or same department/category pair) instead of failing the import's
        duplicate check — the only way to redeploy an already-deployed layer."""
        geo_zone = GeoZone.objects.filter(id=geozone_id).first()
        if geo_zone is None:
            raise ValueError(f"Geozone {geozone_id} not found")

        department_code, _ = DataDeploymentService._resolve_codes(geo_zone)

        zae = next(
            (
                z
                for z in DetectionsSchemaService.get_zae_layers([department_code])
                if z["id"] == zae_id
            ),
            None,
        )
        if zae is None:
            raise ValueError(f"Zae layer {zae_id} not found for geozone {geozone_id}")

        parameters: Dict[str, Any] = {"--ids": zae_id}
        if override_custom_zones:
            parameters["--override"] = True

        return {
            "geozone_name": geo_zone.name,
            "zae_layer_name": zae["layer_name"],
            "queued_commands": [
                _run_command("import_custom_zones", parameters),
                _queue_overlap_report(geo_zone),
            ],
        }

    @staticmethod
    def _resolve_codes(geo_zone: GeoZone) -> Tuple[str, str]:
        """(department insee_code the dept-scoped commands import from, the geozone's
        OWN unique code for name disambiguation). DEPARTMENT → its insee_code for both;
        COMMUNE → (parent dept insee_code, own iso_code); EPCI → (parent dept insee_code,
        own siren_code)."""
        if geo_zone.geo_zone_type == GeoZoneType.DEPARTMENT:
            insee_code = GeoDepartment.objects.values_list("insee_code", flat=True).get(
                id=geo_zone.id
            )
            return insee_code, insee_code
        # commune / epci: parent department insee_code + the zone's own unique code
        own = {
            GeoZoneType.COMMUNE: (GeoCommune, "iso_code"),
            GeoZoneType.EPCI: (GeoEpci, "siren_code"),
        }.get(geo_zone.geo_zone_type)
        if own is None:
            raise ValueError(
                f"Geozone type {geo_zone.geo_zone_type} is not deployable "
                "(expected DEPARTMENT, COMMUNE or EPCI)"
            )
        model, own_code_field = own
        row = model.objects.values("department__insee_code", own_code_field).get(
            id=geo_zone.id
        )
        return row["department__insee_code"], row[own_code_field]

    @staticmethod
    def _effective_geo_zones(geo_zone: GeoZone) -> List[GeoZone]:
        """Geo zones to actually scope TileSets / UserGroups to.

        Every level — including EPCI — maps to itself: the permission layer reaches a
        detection's collectivity through DetectionObject.commune and its FKs, so an
        EPCI-scoped group resolves its communes without them being enumerated here.
        (An EPCI used to be dissolved into its communes because the app had no EPCI
        level; scoping to the EPCI itself now keeps a later commune-to-EPCI change
        reflected automatically instead of frozen at deployment time.)"""
        return [geo_zone]

    @staticmethod
    def _create_batch_tile_sets(
        geo_zone: GeoZone, geozone_code: str, batches: List[Dict[str, Any]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """One TileSet per batch, named "{geozone} ({code}) {year}" — the code keeps the
        globally-unique name distinct between same-named geozones. Idempotent by name, so
        a re-run (or two same-year batches) reuses the existing TileSet. Batches without a
        tiles url or source year can't be deployed and are reported back as skipped.
        Returns records of {batch_id, tile_set_id, name, activate} for the detections
        import — `activate` marking the import that reveals a freshly created TileSet."""
        batch_tile_sets: List[Dict[str, Any]] = []
        skipped_batches: List[Dict[str, Any]] = []
        effective_geo_zones = DataDeploymentService._effective_geo_zones(geo_zone)

        for batch in batches:
            # A bad batch is skipped, not fatal — one of them must not roll back the rest.
            if _undeployable_reason(batch) is not None:
                skipped_batches.append({"id": batch["id"], "name": batch["batch_name"]})
                continue
            year = batch["src_image_year"]
            url = batch_tiles_url_to_xyz(batch["batch_tiles_url"])

            name = f"{geo_zone.name} ({geozone_code}) {year}"
            # get_or_create (by unique name) makes re-runs idempotent and narrows the
            # concurrent same-name race; a url collision still raises IntegrityError,
            # caught in run_deployment.
            tile_set, created = TileSet.objects.get_or_create(
                name=name,
                defaults={
                    "url": url,
                    # Born hidden so users never see a half-imported millesime; the
                    # batch's import_detections flips it to VISIBLE when it completes.
                    # `defaults` only applies on creation, so a REUSED TileSet keeps its
                    # status — it may already have users on it.
                    "tile_set_status": TileSetStatus.DEACTIVATED,
                    "date": date(int(year), 1, 1),
                    "tile_set_scheme": TileSetScheme.xyz,
                    "tile_set_type": DEPLOYMENT_TILE_SET_TYPE,
                    "min_zoom": DEPLOYMENT_TILE_SET_MIN_ZOOM,
                    "max_zoom": DEPLOYMENT_TILE_SET_MAX_ZOOM,
                },
            )
            tile_set.geo_zones.add(*effective_geo_zones)
            batch_tile_sets.append(
                {
                    "batch_id": batch["id"],
                    "tile_set_id": tile_set.id,
                    "name": name,
                    "created": created,
                }
            )

        # Only a TileSet this deploy created gets activated, and only by the LAST import
        # writing into it — two same-year batches share one TileSet, and the earlier
        # import must not reveal one that is still filling.
        created_tile_set_ids = {
            bts["tile_set_id"] for bts in batch_tile_sets if bts.pop("created")
        }
        for bts in reversed(batch_tile_sets):
            bts["activate"] = bts["tile_set_id"] in created_tile_set_ids
            created_tile_set_ids.discard(bts["tile_set_id"])

        return batch_tile_sets, skipped_batches

    @staticmethod
    def _upsert_cabanisation_group(
        name: str,
        user_group_type: str,
        geo_zones: List[GeoZone],
        cabanisation_category: ObjectTypeCategory,
    ) -> UserGroup:
        """get_or_create a group by its (unique) name, linked to the geozones and the
        Cabanisation category. Idempotent."""
        user_group, _ = UserGroup.objects.get_or_create(
            name=name, defaults={"user_group_type": user_group_type}
        )
        user_group.geo_zones.add(*geo_zones)
        user_group.object_type_categories.add(cabanisation_category)
        DataDeploymentService._link_custom_zones(user_group, geo_zones)
        return user_group

    @staticmethod
    def _link_custom_zones(user_group: UserGroup, geo_zones: List[GeoZone]) -> None:
        """Give the group every ACTIVE zone à enjeux attached to its collectivities.
        The whole app is gated on this M2M (GeoCustomZonePermission), so a group without
        it sees an empty map. import_custom_zones does the mirror pass (zone -> existing
        groups) for zones created after the group.

        Both sides label their collectivities at any level of the hierarchy — a group is
        scoped to communes (an EPCI expands to them) while an imported zone lists only
        its department — so the group's zones are widened to the whole
        commune/epci/department/region chain before intersecting the two M2Ms."""
        zone_ids = {geo_zone.id for geo_zone in geo_zones}
        related_ids = GeoCommune.objects.filter(
            Q(id__in=zone_ids) | Q(epci_id__in=zone_ids) | Q(department_id__in=zone_ids)
        ).values_list("id", "epci_id", "department_id", "department__region_id")
        scope_ids = zone_ids.union(*map(set, related_ids))
        scope_ids.discard(None)  # communes without an epci

        user_group.geo_custom_zones.add(
            *GeoCustomZone.objects.active()
            .filter(geo_zones__id__in=scope_ids)
            .distinct()
            .values_list("id", flat=True)
        )

    @staticmethod
    def _create_user_group(
        geo_zone: GeoZone,
        geozone_code: str,
        user_group_type: str,
        cabanisation_category: ObjectTypeCategory,
    ) -> UserGroup:
        """Idempotent "Cabanisation {geozone} ({code})" group, scoped to the geozone. The
        code disambiguates same-named geozones so a second one never reuses (and widens
        the access of) another's group."""
        name = f"Cabanisation {geo_zone.name} ({geozone_code})"
        return DataDeploymentService._upsert_cabanisation_group(
            name,
            user_group_type,
            DataDeploymentService._effective_geo_zones(geo_zone),
            cabanisation_category,
        )

    @staticmethod
    def _ensure_department_ddtm_group(
        department: GeoDepartment,
        department_code: str,
        cabanisation_category: ObjectTypeCategory,
    ) -> Optional[UserGroup]:
        """Ensure a DDTM-level group is linked to the department. Skipped if one already
        is — so deploying several communes of one department wires up a single shared DDTM
        group, and a department deploy reuses the DDTM group it just created."""
        if UserGroup.objects.filter(
            user_group_type=UserGroupType.DDTM, geo_zones=department
        ).exists():
            return None
        name = f"Cabanisation {department.name} ({department_code})"
        return DataDeploymentService._upsert_cabanisation_group(
            name, UserGroupType.DDTM, [department], cabanisation_category
        )

    @staticmethod
    def _queue_commands(
        geo_zone: GeoZone,
        department_code: str,
        batch_tile_sets: List[Dict[str, Any]],
        zae_layer_ids: Optional[List[int]] = None,
        override_custom_zones: bool = False,
    ) -> List[Dict[str, str]]:
        """Enqueue the import commands in dependency order. The sequential_commands
        queue (concurrency 1) runs them one at a time in this exact order."""
        # Resolve the custom-zones args first (pure reads); _run_command dispatches
        # eagerly, so the enqueue order below must stay the dependency order.
        custom_zones_params = DataDeploymentService._resolve_custom_zones_params(
            department_code, zae_layer_ids, override_custom_zones
        )
        queued: List[Dict[str, str]] = []
        if custom_zones_params is not None:
            queued.append(_run_command("import_custom_zones", custom_zones_params))
        queued.append(
            _run_command("create_tile", {"--geozone-uuid": str(geo_zone.uuid)})
        )
        queued.append(
            _run_command("import_parcels", {"--department-code": department_code})
        )
        queued += _queue_detection_imports(batch_tile_sets)
        queued.append(_queue_overlap_report(geo_zone))
        # --persist-data is mandatory: without it import_sitadel is a dry run.
        queued.append(
            _run_command(
                "import_sitadel",
                {"--department-code": department_code, "--persist-data": True},
            )
        )
        return queued

    @staticmethod
    def _resolve_custom_zones_params(
        department_code: str,
        zae_layer_ids: Optional[List[int]],
        override_custom_zones: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Args for import_custom_zones, or None to skip it entirely.
        zae_layer_ids None -> every zae layer of the department (--department-code).
        zae_layer_ids list -> only the ids that actually belong to the department
        (--ids), so an out-of-scope id is never imported; an empty selection skips it."""
        override = {"--override": True} if override_custom_zones else {}
        if zae_layer_ids is None:
            return {"--department-code": department_code, **override}
        dept_zae_ids = {
            zae["id"]
            for zae in DetectionsSchemaService.get_zae_layers([department_code])
        }
        selected = [zae_id for zae_id in zae_layer_ids if zae_id in dept_zae_ids]
        if not selected:
            return None
        return {"--ids": selected, **override}
