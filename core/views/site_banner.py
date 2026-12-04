from rest_framework import status
from rest_framework.permissions import SAFE_METHODS, AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from core.models.site_banner import APP_PLACEMENTS, LOGIN_PLACEMENTS
from core.models.user import UserRole
from core.serializers.site_banner import (
    SiteBannerInputSerializer,
    SiteBannerPublicSerializer,
    SiteBannerSerializer,
)
from core.services.site_banner import SiteBannerService
from core.utils.permissions import IsActiveAuthenticated, SuperAdminRolePermission
from core.utils.user_action_log import UserActionLogMixin


class SiteBannerView(UserActionLogMixin, APIView):
    """The banner above every page of the app: read by every user, set by the super admins."""

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return [IsActiveAuthenticated()]
        return [SuperAdminRolePermission()]

    def get(self, request):
        banner = SiteBannerService.get()

        # the super admins still edit a hidden banner, or one only on the login page
        if banner is None or (
            request.user.user_role != UserRole.SUPER_ADMIN
            and not (banner.visible and banner.placement in APP_PLACEMENTS)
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


class SiteBannerLoginView(APIView):
    """The banner of the login page, read before any login."""

    permission_classes = [AllowAny]
    # a stale token left in the browser must not hide it
    authentication_classes = []
    # Every display of the login form calls it: in the "anon" bucket, shared by the agents
    # behind one IP, it would use up their password resets.
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "site_banner_login"

    def get(self, request):
        banner = SiteBannerService.get()

        if banner is None or not (
            banner.visible and banner.placement in LOGIN_PLACEMENTS
        ):
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response(SiteBannerPublicSerializer(banner).data)
