import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    """The control plan is open to every group: its flag leaves the catalogue and the
    groups that carried it."""

    dependencies = [
        ("core", "0149_detection_source_bdtopo_osm"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                UPDATE core_usergroup
                SET feature_flags = array_remove(feature_flags, 'PLAN_DE_CONTROLE')
                WHERE 'PLAN_DE_CONTROLE' = ANY(feature_flags)
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.AlterField(
            model_name="usergroup",
            name="feature_flags",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(choices=[], max_length=255),
                blank=True,
                default=list,
                size=None,
            ),
        ),
    ]
