from django.db import migrations, models
from django.utils import timezone


def close_extra_active_plans(apps, schema_editor):
    """A group keeps its most recent active plan; the others are closed as the service
    closes a plan: their drafts dropped, the statuses left as they are."""
    ControlPlan = apps.get_model("core", "ControlPlan")
    ControlPlanWave = apps.get_model("core", "ControlPlanWave")
    ControlPlanParcel = apps.get_model("core", "ControlPlanParcel")

    kept_group_ids = set()
    for control_plan in ControlPlan.objects.filter(
        control_plan_status="ACTIVE", deleted=False
    ).order_by("user_group_id", "-created_at", "-id"):
        if control_plan.user_group_id not in kept_group_ids:
            kept_group_ids.add(control_plan.user_group_id)
            continue

        drafts = ControlPlanWave.objects.filter(
            control_plan=control_plan, control_plan_wave_status="DRAFT"
        )
        ControlPlanParcel.objects.filter(
            wave__in=drafts, control_plan_parcel_status="PROPOSED"
        ).delete()
        drafts.delete()

        control_plan.control_plan_status = "CLOSED"
        control_plan.closed_at = timezone.now()
        control_plan.save(update_fields=["control_plan_status", "closed_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0142_control_plan_several_active"),
    ]

    operations = [
        migrations.RunPython(close_extra_active_plans, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="controlplan",
            name="control_plan_end_after_start",
        ),
        migrations.RemoveField(
            model_name="controlplan",
            name="start_date",
        ),
        migrations.RemoveField(
            model_name="controlplan",
            name="end_date",
        ),
        migrations.AddConstraint(
            model_name="controlplan",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("control_plan_status", "ACTIVE"), ("deleted", False)
                ),
                fields=("user_group",),
                name="control_plan_one_active_per_group",
            ),
        ),
    ]
