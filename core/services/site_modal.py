import uuid
from datetime import date
from typing import List, Optional
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from core.models.site_modal import SITE_MODAL_ID, SiteModal, SiteModalAudience
from core.models.user import User
from core.models.user_group import UserGroup

# The expiry date is a Paris date, whatever the viewer's timezone.
EXPIRY_TIMEZONE = ZoneInfo("Europe/Paris")


class SiteModalService:
    @staticmethod
    def get() -> Optional[SiteModal]:
        return SiteModal.objects.filter(id=SITE_MODAL_ID).first()

    @staticmethod
    def today() -> date:
        return timezone.localdate(timezone=EXPIRY_TIMEZONE)

    @staticmethod
    def is_expired(modal: SiteModal) -> bool:
        return (
            modal.expires_on is not None
            and modal.expires_on <= SiteModalService.today()
        )

    @staticmethod
    def get_for_user(user: User) -> Optional[SiteModal]:
        modal = SiteModalService.get()

        if modal is None or not modal.visible or SiteModalService.is_expired(modal):
            return None

        if (
            modal.audience == SiteModalAudience.USER_GROUPS
            and not modal.user_groups.filter(
                deleted=False, user_user_groups__user=user
            ).exists()
        ):
            return None

        return modal

    @staticmethod
    @transaction.atomic
    def save(
        title: str,
        body: str,
        visible: bool,
        audience: str,
        user_groups: List[UserGroup],
        expires_on: Optional[date],
        links: List[dict],
        show_again: bool,
    ) -> SiteModal:
        defaults = {
            "title": title,
            "body": body,
            "visible": visible,
            "audience": audience,
            "expires_on": expires_on,
            "links": links,
        }
        if show_again:
            defaults["revision"] = uuid.uuid4()

        modal, _ = SiteModal.objects.update_or_create(
            id=SITE_MODAL_ID, defaults=defaults
        )
        modal.user_groups.set(user_groups)
        return modal
