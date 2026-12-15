from django.db import models
from django.db.models import Q

from common.models.timestamped import TimestampedModelMixin
from common.models.uuid import UuidModelMixin

# One row, always this id; no row means the default (super admins only).
PROCONNECT_SETTINGS_ID = 1


class ProConnectSettings(TimestampedModelMixin, UuidModelMixin):
    # ProConnect required for every account, not only the super admins. Has no effect
    # while ProConnect is not configured (core.services.proconnect.is_enabled).
    required_for_all_users = models.BooleanField(default=False)

    class Meta:
        indexes = UuidModelMixin.Meta.indexes + []
        constraints = [
            models.CheckConstraint(
                condition=Q(id=PROCONNECT_SETTINGS_ID),
                name="proconnect_settings_single_row",
            ),
        ]
