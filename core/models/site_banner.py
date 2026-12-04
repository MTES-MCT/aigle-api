from django.db import models
from django.db.models import Q

from common.constants.models import DEFAULT_MAX_LENGTH
from common.models.timestamped import TimestampedModelMixin
from common.models.uuid import UuidModelMixin

# The app has one banner: its row always has this id.
SITE_BANNER_ID = 1


class SiteBannerType(models.TextChoices):
    # the generic DSFR notice types (fr-notice--info, --warning, --alert)
    INFO = "INFO", "INFO"
    WARNING = "WARNING", "WARNING"
    ALERT = "ALERT", "ALERT"


class SiteBannerPlacement(models.TextChoices):
    APP = "APP", "APP"
    LOGIN = "LOGIN", "LOGIN"
    APP_AND_LOGIN = "APP_AND_LOGIN", "APP_AND_LOGIN"


APP_PLACEMENTS = [SiteBannerPlacement.APP, SiteBannerPlacement.APP_AND_LOGIN]
LOGIN_PLACEMENTS = [SiteBannerPlacement.LOGIN, SiteBannerPlacement.APP_AND_LOGIN]


class SiteBanner(TimestampedModelMixin, UuidModelMixin):
    title = models.CharField(max_length=DEFAULT_MAX_LENGTH)
    # Sanitized HTML from the admin rich text editor.
    body = models.TextField(blank=True, default="")
    banner_type = models.CharField(
        max_length=DEFAULT_MAX_LENGTH,
        choices=SiteBannerType.choices,
        default=SiteBannerType.INFO,
    )
    visible = models.BooleanField(default=False)
    # every page of the app once logged in, the login page, or both
    placement = models.CharField(
        max_length=DEFAULT_MAX_LENGTH,
        choices=SiteBannerPlacement.choices,
        default=SiteBannerPlacement.APP,
    )
    # [{"label": ..., "url": ...}]: buttons under the text, opened in a new tab.
    links = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = UuidModelMixin.Meta.indexes + []
        constraints = [
            models.CheckConstraint(
                condition=Q(id=SITE_BANNER_ID), name="site_banner_single_row"
            ),
        ]
