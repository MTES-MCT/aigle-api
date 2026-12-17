import uuid

from django.db import models
from django.db.models import Q

from common.constants.models import DEFAULT_MAX_LENGTH
from common.models.timestamped import TimestampedModelMixin
from common.models.uuid import UuidModelMixin
from core.models.user_group import UserGroup

# The app has one modal: its row always has this id.
SITE_MODAL_ID = 1


class SiteModalAudience(models.TextChoices):
    ALL = "ALL", "ALL"
    USER_GROUPS = "USER_GROUPS", "USER_GROUPS"


class SiteModal(TimestampedModelMixin, UuidModelMixin):
    title = models.CharField(max_length=DEFAULT_MAX_LENGTH)
    # Sanitized HTML from the admin rich text editor.
    body = models.TextField(blank=True, default="")
    visible = models.BooleanField(default=False)
    audience = models.CharField(
        max_length=DEFAULT_MAX_LENGTH,
        choices=SiteModalAudience.choices,
        default=SiteModalAudience.ALL,
    )
    # the members of these groups, when the audience is USER_GROUPS
    user_groups = models.ManyToManyField(
        UserGroup, related_name="site_modals", blank=True
    )
    # First day it is no longer shown (Paris date).
    expires_on = models.DateField(null=True, blank=True)
    # [{"label": ..., "url": ...}]: buttons of the footer, an absolute url (new tab) or an app path.
    links = models.JSONField(default=list, blank=True)
    # The browser remembers the revision each user has seen: a new one shows the modal to everyone again.
    revision = models.UUIDField(default=uuid.uuid4)

    class Meta:
        indexes = UuidModelMixin.Meta.indexes + []
        constraints = [
            models.CheckConstraint(
                condition=Q(id=SITE_MODAL_ID), name="site_modal_single_row"
            ),
        ]
