from urllib.parse import urlparse

from rest_framework import serializers

from core.models.site_modal import SiteModal, SiteModalAudience
from core.models.user_group import UserGroup
from core.serializers import UuidTimestampedModelSerializerMixin
from core.services.site_modal import SiteModalService
from core.utils.html import sanitize_rich_text

SITE_MODAL_MAX_LINKS = 3


class SiteModalLinkSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=100)
    # an absolute url, opened in a new tab, or a path of the app (« /control-plan »)
    url = serializers.CharField(max_length=1024)

    def validate_url(self, value: str) -> str:
        value = value.strip()

        # « //host » is another site
        if value.startswith("/") and not value.startswith("//"):
            return value

        parsed = urlparse(value)
        if parsed.scheme not in ["http", "https"] or not parsed.netloc:
            raise serializers.ValidationError(
                "Le lien doit commencer par https:// ou par / pour une page d’AIGLE"
            )
        return value


class SiteModalUserGroupSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserGroup
        fields = ["uuid", "name"]


class SiteModalSerializer(UuidTimestampedModelSerializerMixin):
    class Meta(UuidTimestampedModelSerializerMixin.Meta):
        model = SiteModal
        fields = UuidTimestampedModelSerializerMixin.Meta.fields + [
            "title",
            "body",
            "visible",
            "audience",
            "user_groups",
            "expires_on",
            "expired",
            "links",
        ]

    user_groups = serializers.SerializerMethodField()
    expired = serializers.SerializerMethodField()
    links = SiteModalLinkSerializer(many=True, read_only=True)

    def get_user_groups(self, modal: SiteModal):
        user_groups = modal.user_groups.filter(deleted=False).order_by("name")
        return SiteModalUserGroupSerializer(user_groups, many=True).data

    def get_expired(self, modal: SiteModal) -> bool:
        return SiteModalService.is_expired(modal)


class SiteModalCurrentSerializer(serializers.ModelSerializer):
    """What a user is shown."""

    class Meta:
        model = SiteModal
        fields = ["revision", "title", "body", "links"]

    links = SiteModalLinkSerializer(many=True, read_only=True)


class SiteModalInputSerializer(serializers.ModelSerializer):
    class Meta:
        model = SiteModal
        fields = [
            "title",
            "body",
            "visible",
            "audience",
            "user_group_uuids",
            "expires_on",
            "links",
            "show_again",
        ]
        extra_kwargs = {
            "visible": {"required": True},
            "audience": {"required": True},
        }

    user_group_uuids = serializers.ListField(
        child=serializers.UUIDField(), required=False
    )
    links = SiteModalLinkSerializer(many=True, required=False)
    # shown again to the users who have already seen it
    show_again = serializers.BooleanField(required=False, default=False)

    def validate_body(self, value: str) -> str:
        return sanitize_rich_text(value)

    def validate_links(self, value):
        if len(value) > SITE_MODAL_MAX_LINKS:
            raise serializers.ValidationError(
                f"La modale compte au plus {SITE_MODAL_MAX_LINKS} boutons"
            )
        return [{"label": link["label"], "url": link["url"]} for link in value]

    def validate(self, attrs):
        uuids = set(attrs.get("user_group_uuids") or [])

        if attrs["audience"] != SiteModalAudience.USER_GROUPS:
            attrs["user_groups"] = []
        elif not uuids:
            raise serializers.ValidationError(
                {"user_group_uuids": "Choisissez au moins un groupe"}
            )
        else:
            user_groups = list(UserGroup.objects.filter(uuid__in=uuids, deleted=False))
            if len(user_groups) != len(uuids):
                raise serializers.ValidationError(
                    {"user_group_uuids": "Groupe introuvable"}
                )
            attrs["user_groups"] = user_groups

        attrs.pop("user_group_uuids", None)
        return attrs
