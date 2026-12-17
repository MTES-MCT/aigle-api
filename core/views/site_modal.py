from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.serializers.site_modal import (
    SiteModalCurrentSerializer,
    SiteModalInputSerializer,
    SiteModalSerializer,
)
from core.services.site_modal import SiteModalService
from core.utils.permissions import IsActiveAuthenticated, SuperAdminRolePermission
from core.utils.user_action_log import UserActionLogMixin


class SiteModalView(UserActionLogMixin, APIView):
    """The modal shown once to each user when they open the app: set by the super admins."""

    permission_classes = [SuperAdminRolePermission]

    def get(self, request):
        modal = SiteModalService.get()

        if modal is None:
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response(SiteModalSerializer(modal).data)

    def put(self, request):
        serializer = SiteModalInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # a PUT replaces the whole modal: an omitted field is emptied
        modal = SiteModalService.save(
            **{
                "body": "",
                "expires_on": None,
                "links": [],
                **serializer.validated_data,
            }
        )
        return Response(SiteModalSerializer(modal).data)


class SiteModalCurrentView(APIView):
    """The modal the current user is to be shown, if any: the browser remembers whether they saw it."""

    permission_classes = [IsActiveAuthenticated]

    def get(self, request):
        modal = SiteModalService.get_for_user(request.user)

        if modal is None:
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response(SiteModalCurrentSerializer(modal).data)
