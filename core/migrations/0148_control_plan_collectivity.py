import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone

COLLECTIVITY_TYPES = ["COMMUNE", "EPCI"]
REMOVED_CRITERIA = [
    "communes_uuids",
    "epcis_uuids",
    "score_min",
    "validation_statuses",
    "include_prescribed",
    "min_objects_count",
    "exclude_authorized_parcels",
    "exclude_official_report_parcels",
]


def _collectivity_of(plan, apps):
    """The single commune or EPCI the plan's last wave ran on, else the only commune or
    EPCI its group is attached to."""
    ControlPlanWave = apps.get_model("core", "ControlPlanWave")
    GeoZone = apps.get_model("core", "GeoZone")

    wave = ControlPlanWave.objects.filter(control_plan=plan).order_by("-number").first()
    criteria = wave.criteria if wave else {}
    communes = criteria.get("communes_uuids") or []
    epcis = criteria.get("epcis_uuids") or []
    if len(communes) + len(epcis) == 1:
        return GeoZone.objects.filter(
            uuid=(communes or epcis)[0],
            geo_zone_type__in=COLLECTIVITY_TYPES,
            deleted=False,
        ).first()
    if communes or epcis:
        return None

    zones = list(
        GeoZone.objects.filter(user_groups=plan.user_group_id, deleted=False)[:2]
    )
    if len(zones) == 1 and zones[0].geo_zone_type in COLLECTIVITY_TYPES:
        return zones[0]
    return None


def forwards(apps, schema_editor):
    """A plan now runs on one commune or EPCI. An active plan built on several, or on the
    whole territory, is closed: its statuses stay as they are."""
    ControlPlan = apps.get_model("core", "ControlPlan")
    ControlPlanWave = apps.get_model("core", "ControlPlanWave")

    now = timezone.now()
    for plan in ControlPlan.objects.all():
        plan.collectivity = _collectivity_of(plan, apps)
        if (
            plan.collectivity is None
            and plan.control_plan_status == "ACTIVE"
            and not plan.deleted
        ):
            plan.control_plan_status = "CLOSED"
            plan.closed_at = now
        plan.save(update_fields=["collectivity", "control_plan_status", "closed_at"])

    for wave in ControlPlanWave.objects.all():
        criteria = dict(wave.criteria)
        criteria["official_report_parcels"] = (
            "WITHOUT"
            if criteria.get("exclude_official_report_parcels", True)
            else "ANY"
        )
        criteria["authorized_parcels"] = (
            "WITHOUT" if criteria.get("exclude_authorized_parcels", True) else "ANY"
        )
        for key in REMOVED_CRITERIA:
            criteria.pop(key, None)
        wave.criteria = criteria
        wave.save(update_fields=["criteria"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0147_site_banner_placement"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="controlplan",
            name="control_plan_one_active_per_group",
        ),
        migrations.AddField(
            model_name="controlplan",
            name="collectivity",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="core.geozone",
            ),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="controlplan",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("control_plan_status", "ACTIVE"), ("deleted", False)
                ),
                fields=("user_group", "collectivity"),
                name="control_plan_one_active_per_collectivity",
            ),
        ),
    ]
