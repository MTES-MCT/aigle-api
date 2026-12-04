from django.db import models

from core.models.detection_data import DetectionControlStatus, DetectionValidationStatus
from core.models.tile_set import TileSetStatus, TileSetType

# Written as `history_change_reason` on the detection data rows the plan switches, so the
# activity statistics can tell them from an agent's own edits.
CONTROL_PLAN_HISTORY_CHANGE_REASON = "CONTROL_PLAN"

# « Procédure en cours » on a parcel: an official report and what follows it.
OFFICIAL_REPORT_CONTROL_STATUSES = [
    DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
    DetectionControlStatus.ADMINISTRATIVE_CONSTRAINT,
    DetectionControlStatus.JUGEMENT,
]

# The control went on: the object left « À contrôler » forward.
CONTROLLED_STATUSES = [
    DetectionControlStatus.CONTROLLED_FIELD,
    DetectionControlStatus.PRIOR_LETTER_SENT,
    DetectionControlStatus.OFFICIAL_REPORT_DRAWN_UP,
    DetectionControlStatus.ADMINISTRATIVE_CONSTRAINT,
    DetectionControlStatus.JUGEMENT,
    DetectionControlStatus.OBSERVARTION_REPORT_REDACTED,
    DetectionControlStatus.REHABILITATED,
]

# An object found legal or a false detection needs no control any more.
CLOSED_VALIDATION_STATUSES = [
    DetectionValidationStatus.LEGITIMATE,
    DetectionValidationStatus.INVALIDATED,
]

# The objects a plan takes: to verify or suspect (ILLEGAL is not set any more but still in
# data: it rides with SUSPECT), with a detection score of DEFAULT_SCORE_MIN or more, not
# prescribed. Fixed: the agent picks none of them.
PLAN_VALIDATION_STATUSES = [
    DetectionValidationStatus.DETECTED_NOT_VERIFIED,
    DetectionValidationStatus.SUSPECT,
    DetectionValidationStatus.ILLEGAL,
]

# Tile sets that hold the « current » detection of an object (the most recent one).
CURRENT_DETECTION_TILE_SET_TYPES = [TileSetType.BACKGROUND, TileSetType.PARTIAL]
EXCLUDED_TILE_SET_STATUSES = [TileSetStatus.DEACTIVATED]

DEFAULT_SCORE_MIN = 0.3
MAX_PARCELS_COUNT = 5000
# Beyond the parcels asked for, this many more are stored as a waiting list (at least as
# many as asked): excluding a proposed parcel brings the next one in.
MIN_WAITING_LIST_SIZE = 500
PROPOSAL_STATEMENT_TIMEOUT_MS = 20000


class ControlPlanSort(models.TextChoices):
    """The order the agent picks at the second step: it also decides which parcels make
    the plan (its first ones, as many as asked)."""

    # the most objects to treat first, the most recently seen next
    OBJECTS_COUNT = "OBJECTS_COUNT", "OBJECTS_COUNT"
    # the most recently seen object first (first millésime it shows on), the most objects next
    RECENT_DETECTION = "RECENT_DETECTION", "RECENT_DETECTION"
    # the nearest estimated prescription first, the most objects next
    PRESCRIPTION_SOON = "PRESCRIPTION_SOON", "PRESCRIPTION_SOON"


DEFAULT_SORT = ControlPlanSort.OBJECTS_COUNT


class ControlPlanParcelCriterion(models.TextChoices):
    """« Parcelles avec procédure en cours » and « Autorisation d'urbanisme »: whether the
    parcels holding one are left out, kept alone, or both kept."""

    WITHOUT = "WITHOUT", "WITHOUT"
    WITH = "WITH", "WITH"
    ANY = "ANY", "ANY"


DEFAULT_PARCEL_CRITERION = ControlPlanParcelCriterion.WITHOUT

# « Bientôt prescrites »: an object's construction is dated from the first millésime it
# shows on (the latest it can have been built: its prescription may come earlier), and only
# when an older millésime saw the place without it. A date already past is not « soon ».

# An object enters a plan while not controlled yet, or set « À contrôler » outside it.
PLANNABLE_CONTROL_STATUSES = [
    DetectionControlStatus.NOT_CONTROLLED,
    DetectionControlStatus.TO_CONTROL,
]


class ControlPlanFollowUpStatus(models.TextChoices):
    TO_CONTROL = "TO_CONTROL", "TO_CONTROL"
    CONTROLLED = "CONTROLLED", "CONTROLLED"
    RELEASED = "RELEASED", "RELEASED"


class ControlPlanParcelSection(models.TextChoices):
    PROPOSED = "PROPOSED", "PROPOSED"
    WAITING = "WAITING", "WAITING"
    EXCLUDED = "EXCLUDED", "EXCLUDED"
    PLANNED = "PLANNED", "PLANNED"
    REMOVED = "REMOVED", "REMOVED"


class ControlPlanObjectState(models.TextChoices):
    """Where an object stands in a group's active plan, for its sheet on the map."""

    NO_PLAN = "NO_PLAN", "NO_PLAN"
    OBJECT_IN_PLAN = "OBJECT_IN_PLAN", "OBJECT_IN_PLAN"
    # its parcel is in the plan, not the object (another type, detected since…)
    PARCEL_IN_PLAN = "PARCEL_IN_PLAN", "PARCEL_IN_PLAN"
    # no wave validated yet: the plan takes no parcel by hand
    IN_PREPARATION = "IN_PREPARATION", "IN_PREPARATION"
    NO_PARCEL = "NO_PARCEL", "NO_PARCEL"
    # none of the parcel's objects can turn « À contrôler »
    NOTHING_TO_CONTROL = "NOTHING_TO_CONTROL", "NOTHING_TO_CONTROL"
    ADDABLE = "ADDABLE", "ADDABLE"
