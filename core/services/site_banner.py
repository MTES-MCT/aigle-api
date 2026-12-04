from typing import List, Optional

from core.models.site_banner import SITE_BANNER_ID, SiteBanner


class SiteBannerService:
    @staticmethod
    def get() -> Optional[SiteBanner]:
        return SiteBanner.objects.filter(id=SITE_BANNER_ID).first()

    @staticmethod
    def save(
        title: str,
        body: str,
        banner_type: str,
        visible: bool,
        placement: str,
        links: List[dict],
    ) -> SiteBanner:
        banner, _ = SiteBanner.objects.update_or_create(
            id=SITE_BANNER_ID,
            defaults={
                "title": title,
                "body": body,
                "banner_type": banner_type,
                "visible": visible,
                "placement": placement,
                "links": links,
            },
        )
        return banner
