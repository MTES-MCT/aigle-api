from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from core.serializers.proconnect_settings import (
    ProConnectSettingsInputSerializer,
    ProConnectSettingsSerializer,
)
from core.services.proconnect import ProConnectService
from core.utils.permissions import SuperAdminRolePermission
from core.utils.user_action_log import UserActionLogMixin


class ProConnectSettingsView(UserActionLogMixin, APIView):
    """ProConnect exigé des super-administrateurs seulement, ou de tous les utilisateurs."""

    permission_classes = [SuperAdminRolePermission]

    def get(self, request):
        return Response(
            ProConnectSettingsSerializer(ProConnectService.get_settings()).data
        )

    def put(self, request):
        serializer = ProConnectSettingsInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            settings = ProConnectService.set_required_for_all_users(
                required=serializer.validated_data["required_for_all_users"],
                user=request.user,
            )
        except ValueError as error:
            raise serializers.ValidationError({"required_for_all_users": [str(error)]})

        return Response(ProConnectSettingsSerializer(settings).data)
