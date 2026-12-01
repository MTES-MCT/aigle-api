from rest_framework import status
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models.user import UserRole
from core.serializers.site_banner import (
    SiteBannerInputSerializer,
    SiteBannerSerializer,
)
from core.services.site_banner import SiteBannerService
from core.utils.permissions import IsActiveAuthenticated, SuperAdminRolePermission
from core.utils.user_action_log import UserActionLogMixin


class SiteBannerView(UserActionLogMixin, APIView):
    """The banner above every page: read by every user, set by the super admins."""

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return [IsActiveAuthenticated()]
        return [SuperAdminRolePermission()]

    def get(self, request):
        banner = SiteBannerService.get()

        # a hidden banner is still edited by the super admins
        if banner is None or (
            not banner.visible and request.user.user_role != UserRole.SUPER_ADMIN
        ):
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response(SiteBannerSerializer(banner).data)

    def put(self, request):
        serializer = SiteBannerInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # a PUT replaces the whole banner: an omitted body or links is emptied
        banner = SiteBannerService.save(
            **{"body": "", "links": [], **serializer.validated_data}
        )
        return Response(SiteBannerSerializer(banner).data)
