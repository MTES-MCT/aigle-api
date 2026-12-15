from django.contrib.auth import authenticate, get_user_model
from rest_framework import exceptions, serializers, status
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer as SimpleJWTTokenRefreshSerializer,
)
from rest_framework_simplejwt.settings import api_settings

from core.models.user import UserRole
from core.services.proconnect import (
    PROCONNECT_REQUIRED_CODE,
    PROCONNECT_REQUIRED_MESSAGE,
    is_proconnect_token,
    is_required_for_all_users,
    requires_proconnect,
)


class LoginErrorCode:
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"
    ACCOUNT_DEACTIVATED = "ACCOUNT_DEACTIVATED"
    PROCONNECT_REQUIRED = PROCONNECT_REQUIRED_CODE


class LoginError(exceptions.APIException):
    # Not a ValidationError: is_valid() would wrap "code" into a list.
    status_code = status.HTTP_400_BAD_REQUEST

    def __init__(self, message: str, code: str):
        super().__init__(detail={"non_field_errors": [message], "code": code})


def validate_login_user(user) -> None:
    if not user:
        raise LoginError(
            "Aucun compte actif trouvé avec ces identifiants.",
            LoginErrorCode.INVALID_CREDENTIALS,
        )
    if not user.is_active:
        raise LoginError("Ce compte est inactif.", LoginErrorCode.ACCOUNT_INACTIVE)
    if user.user_role == UserRole.DEACTIVATED:
        raise LoginError(
            "Votre compte est désactivé.", LoginErrorCode.ACCOUNT_DEACTIVATED
        )


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    def validate(self, attrs):
        # Avant tout calcul de hash : la réponse est la même pour tous les comptes, et le
        # mot de passe n'est plus vérifié du tout, donc plus attaquable.
        if is_required_for_all_users():
            raise LoginError(
                PROCONNECT_REQUIRED_MESSAGE, LoginErrorCode.PROCONNECT_REQUIRED
            )

        email = attrs.get("email")
        password = attrs.get("password")

        if email is None:
            email = attrs.get(self.username_field)

        user = authenticate(email=email, password=password)
        validate_login_user(user)

        return super().validate(attrs)


class TokenRefreshSerializer(SimpleJWTTokenRefreshSerializer):
    """Une session de super-administrateur ouverte sans ProConnect ne se renouvelle pas."""

    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        user = (
            get_user_model()
            .objects.filter(
                **{api_settings.USER_ID_FIELD: refresh.get(api_settings.USER_ID_CLAIM)}
            )
            .first()
        )

        if user and requires_proconnect(user) and not is_proconnect_token(refresh):
            raise AuthenticationFailed(
                PROCONNECT_REQUIRED_MESSAGE, "proconnect_required"
            )

        return super().validate(attrs)


class ProConnectLoginInputSerializer(serializers.Serializer):
    """Ce que ProConnect a renvoyé au front, et le `flow` reçu au départ."""

    code = serializers.CharField(max_length=2048)
    state = serializers.CharField(max_length=2048)
    flow = serializers.CharField(max_length=2048)
    # RFC 9207 : l'émetteur de la réponse d'autorisation, quand ProConnect le rend.
    iss = serializers.CharField(max_length=2048, required=False, allow_blank=True)
