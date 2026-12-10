import csv
from pathlib import Path

from django.db import migrations
from psycopg2.extras import execute_values

# Hérault and Gard objects imported from SIA (the former app) got the type validated
# there, so a retype made in SIA is invisible to the history 0152 read. Source: the SIA
# dump of 2024-12-02 (`relevant_detections`: `type_id` predicted or drawn, never
# rewritten; `validation` chosen by the user). An object takes the predicted type of its
# most recent SIA detection when that one was retyped, unless our side changed the type:
# an original type already set, a current type other than the one validated in SIA, or
# another type in our history.
#
# Hérault: the SIA detection id is the `import_id` of the `sia_*_herault` batches.
# Gard: copied from a former preprod, its import_id leads nowhere; its objects were
# matched to SIA by geometry on production, so they are listed by their uuid there
# (preprod shares most of them).
DATA_DIR = Path(__file__).parent / "data"
HERAULT_DATA_FILE = DATA_DIR / "sia_herault_retyped_detections.csv"
GARD_DATA_FILE = DATA_DIR / "sia_gard_retyped_objects.csv"

SIA_HERAULT_BATCHES = (
    "sia_2012_herault",
    "sia_2015_herault",
    "sia_2018_herault",
    "sia_2021_herault",
)
SIA_GARD_BATCHES = ("sia_2018_gard", "sia_2021_gard")

# SIA `annotation_types` id -> Aigle object type name.
SIA_OBJECT_TYPES = {
    1: "Caravane",
    2: "Mobil-home",
    3: "Construction en dur",
    6: "Piscine",
    10: "Navire",
    12: "Réservoir d'eau",
    13: "Station d'épuration",
    14: "Tunnel agricole, serre",
    16: "Panneau photovoltaïque",
    17: "Pilône électrique",
    18: "Installation Legere",
    19: "Déchet",
    20: "Engin agricole",
}

# A history type that no longer exists was replaced as a whole, not by a retype.
UNTOUCHED_ON_OUR_SIDE_SQL = """
        AND detection_object.original_object_type_id IS NULL
        AND detection_object.object_type_id = validated_type.id
        AND NOT EXISTS (
            SELECT 1 FROM core_historicaldetectionobject history
            JOIN core_objecttype history_type ON history_type.id = history.object_type_id
            WHERE history.id = detection_object.id
                AND history.object_type_id <> detection_object.object_type_id
        )
"""

HERAULT_BACKFILL_SQL = f"""
    UPDATE core_detectionobject detection_object
    SET original_object_type_id = predicted_type.id
    FROM (
        SELECT DISTINCT ON (detection.detection_object_id)
            detection.detection_object_id, detection.import_id
        FROM core_detection detection
        JOIN core_tileset tile_set ON tile_set.id = detection.tile_set_id
        WHERE detection.batch_id IN %(batches)s
            AND NOT detection.deleted
            AND detection.detection_object_id IN (
                SELECT retyped_detection.detection_object_id
                FROM core_detection retyped_detection
                JOIN sia_retyped_detection sia
                    ON sia.import_id = retyped_detection.import_id
                WHERE retyped_detection.batch_id IN %(batches)s
            )
        ORDER BY detection.detection_object_id, tile_set.date DESC, detection.import_id DESC
    ) last_sia_detection
    JOIN sia_retyped_detection sia ON sia.import_id = last_sia_detection.import_id
    JOIN core_objecttype predicted_type ON predicted_type.name = sia.predicted_type
    JOIN core_objecttype validated_type ON validated_type.name = sia.validated_type
    WHERE detection_object.id = last_sia_detection.detection_object_id
        {UNTOUCHED_ON_OUR_SIDE_SQL}
"""

GARD_BACKFILL_SQL = f"""
    UPDATE core_detectionobject detection_object
    SET original_object_type_id = predicted_type.id
    FROM sia_retyped_object sia
    JOIN core_objecttype predicted_type ON predicted_type.name = sia.predicted_type
    JOIN core_objecttype validated_type ON validated_type.name = sia.validated_type
    WHERE detection_object.uuid = sia.object_uuid
        {UNTOUCHED_ON_OUR_SIDE_SQL}
"""


def read_data_file(path, key_column):
    with path.open(newline="") as file:
        return [
            (
                row[key_column],
                SIA_OBJECT_TYPES[int(row["predicted_type"])],
                SIA_OBJECT_TYPES[int(row["validated_type"])],
            )
            for row in csv.DictReader(file)
        ]


def _load(cursor, table, key_definition, rows):
    cursor.execute(f"DROP TABLE IF EXISTS {table}")
    cursor.execute(
        f"""
        CREATE TEMP TABLE {table} (
            {key_definition} PRIMARY KEY,
            predicted_type varchar NOT NULL,
            validated_type varchar NOT NULL
        ) ON COMMIT DROP
        """
    )
    execute_values(cursor, f"INSERT INTO {table} VALUES %s", rows, page_size=1000)
    cursor.execute(f"ANALYZE {table}")


def check_object_types(cursor):
    """The types are joined by name: a renamed one would silently drop its objects."""
    cursor.execute("SELECT name FROM core_objecttype")
    names = {name for (name,) in cursor.fetchall()}
    missing = sorted(set(SIA_OBJECT_TYPES.values()) - names)
    if not missing:
        return

    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM core_detection WHERE batch_id IN %s)",
        [SIA_HERAULT_BATCHES + SIA_GARD_BATCHES],
    )
    if cursor.fetchone()[0]:
        raise RuntimeError(
            f"SIA detections but no object type named {missing}: "
            "update SIA_OBJECT_TYPES before migrating"
        )


def backfill_herault(cursor, retyped_detections):
    _load(cursor, "sia_retyped_detection", "import_id bigint", retyped_detections)
    cursor.execute(HERAULT_BACKFILL_SQL, {"batches": SIA_HERAULT_BATCHES})
    return cursor.rowcount


def backfill_gard(cursor, retyped_objects):
    _load(cursor, "sia_retyped_object", "object_uuid uuid", retyped_objects)
    cursor.execute(GARD_BACKFILL_SQL)
    return cursor.rowcount


def backfill_from_sia(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        check_object_types(cursor)
        backfill_herault(cursor, read_data_file(HERAULT_DATA_FILE, "import_id"))
        backfill_gard(cursor, read_data_file(GARD_DATA_FILE, "object_uuid"))


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0152_backfill_original_object_type"),
    ]

    operations = [
        migrations.RunPython(backfill_from_sia, migrations.RunPython.noop),
    ]
