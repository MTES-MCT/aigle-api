from django.db import migrations

# The first type the history knows for each object a user edited (the import and the
# drawing write the creation row since 2024-11), kept when it is no longer the current
# one. In production it matches detections.inference wherever both exist.
BACKFILL_SQL = """
    UPDATE core_detectionobject detection_object
    SET original_object_type_id = first_history.object_type_id
    FROM (
        SELECT DISTINCT ON (history.id) history.id, history.object_type_id
        FROM core_historicaldetectionobject history
        WHERE history.id IN (
            SELECT id FROM core_historicaldetectionobject WHERE history_type = '~'
        )
        ORDER BY history.id, history.history_date, history.history_id
    ) first_history
    WHERE detection_object.id = first_history.id
        AND detection_object.original_object_type_id IS NULL
        AND first_history.object_type_id <> detection_object.object_type_id
        AND EXISTS (
            SELECT 1 FROM core_objecttype WHERE id = first_history.object_type_id
        )
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0151_detection_object_original_object_type"),
    ]

    operations = [
        migrations.RunSQL(BACKFILL_SQL, reverse_sql=migrations.RunSQL.noop),
    ]
