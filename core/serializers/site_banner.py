from urllib.parse import urlparse

from rest_framework import serializers

from core.models.site_banner import SiteBanner
from core.serializers import UuidTimestampedModelSerializerMixin
from core.utils.html import sanitize_rich_text

SITE_BANNER_MAX_LINKS = 4


class SiteBannerLinkSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=100)
    url = serializers.URLField(max_length=1024)

    def validate_url(self, value: str) -> str:
        # URLField also lets ftp:// through
        if urlparse(value).scheme not in ["http", "https"]:
            raise serializers.ValidationError("Le lien doit commencer par https://")
        return value


class SiteBannerSerializer(UuidTimestampedModelSerializerMixin):
    class Meta(UuidTimestampedModelSerializerMixin.Meta):
        model = SiteBanner
        fields = UuidTimestampedModelSerializerMixin.Meta.fields + [
            "title",
            "body",
            "banner_type",
            "visible",
            "placement",
            "links",
        ]

    links = SiteBannerLinkSerializer(many=True, read_only=True)


class SiteBannerPublicSerializer(serializers.ModelSerializer):
    """What the login page shows, to anyone."""

    class Meta:
        model = SiteBanner
        fields = ["title", "body", "banner_type", "links"]

    links = SiteBannerLinkSerializer(many=True, read_only=True)


class SiteBannerInputSerializer(serializers.ModelSerializer):
    class Meta:
        model = SiteBanner
        fields = ["title", "body", "banner_type", "visible", "placement", "links"]
        extra_kwargs = {
            "banner_type": {"required": True},
            "visible": {"required": True},
            "placement": {"required": True},
        }

    links = SiteBannerLinkSerializer(many=True, required=False)

    def validate_body(self, value: str) -> str:
        return sanitize_rich_text(value)

    def validate_links(self, value):
        if len(value) > SITE_BANNER_MAX_LINKS:
            raise serializers.ValidationError(
                f"Le bandeau compte au plus {SITE_BANNER_MAX_LINKS} liens"
            )
        return [{"label": link["label"], "url": link["url"]} for link in value]
