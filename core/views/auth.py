from djoser.views import UserViewSet
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from core.serializers.auth import (
    CustomTokenObtainPairSerializer,
    ProConnectLoginInputSerializer,
)
from core.services.proconnect import (
    PROCONNECT_REQUIRED_CODE,
    PROCONNECT_REQUIRED_MESSAGE,
    ProConnectError,
    ProConnectService,
    is_required_for_all_users,
)


class CustomTokenObtainPairView(TokenObtainPairView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"
    serializer_class = CustomTokenObtainPairSerializer


class LogoutView(APIView):
    """Révoque le refresh token de la session (liste noire simplejwt).

    Sans cette route, se déconnecter ne faisait qu'effacer les jetons du navigateur :
    une copie du refresh token restait valable jusqu'à son expiration, sur un poste
    partagé comme après un vol. Le mot de passe changé ou le compte désactivé n'y
    changeaient rien non plus.

    AllowAny et sans authentification : un access token périmé ne doit pas empêcher de
    révoquer le refresh, et le corps de la requête porte à lui seul la preuve de
    possession du jeton à révoquer. Un jeton déjà révoqué, expiré ou illisible répond
    205 comme les autres — l'appelant n'a rien à en déduire, et la déconnexion côté
    client ne doit jamais échouer.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        refresh = request.data.get("refresh")

        if refresh:
            try:
                RefreshToken(refresh).blacklist()
            except TokenError:
                pass

        return Response(status=status.HTTP_205_RESET_CONTENT)


def proconnect_error_response(error: ProConnectError) -> Response:
    body = {"detail": error.message, "code": error.code}
    if error.logout_url:
        body["logout_url"] = error.logout_url

    return Response(body, status=error.status_code)


class ProConnectView(APIView):
    """Ce que la page de connexion propose : ProConnect seul, ProConnect et le mot de
    passe, ou le mot de passe seul (ProConnect non configuré). Rien sur les comptes."""

    permission_classes = [AllowAny]
    authentication_classes = []
    # Chaque affichage du formulaire l'appelle : sous le seau "anon", que partagent les
    # agents derrière une même IP, il épuiserait leurs réinitialisations de mot de passe.
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proconnect"

    def get(self, request):
        return Response(ProConnectService.status())


class ProConnectAuthorizeView(APIView):
    """URL où envoyer le navigateur pour se connecter avec ProConnect."""

    permission_classes = [AllowAny]
    authentication_classes = []
    # Une connexion de chaque agent quand ProConnect est exigé de tous : pas sous "anon".
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proconnect"

    def get(self, request):
        try:
            return Response(ProConnectService.start())
        except ProConnectError as error:
            return proconnect_error_response(error)


class ProConnectLoginView(APIView):
    """Échange le retour de ProConnect contre la paire de jetons d'une connexion par mot de passe."""

    permission_classes = [AllowAny]
    authentication_classes = []
    # Pas de force brute possible (il faut un code de ProConnect et un flow signé) : pas
    # le seau "login" du mot de passe, trop étroit pour les agents derrière une même IP.
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proconnect_login"

    def post(self, request):
        serializer = ProConnectLoginInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            login = ProConnectService.login(**serializer.validated_data)
        except ProConnectError as error:
            return proconnect_error_response(error)

        return Response(
            {
                "access": login.access,
                "refresh": login.refresh,
                "logout_url": login.logout_url,
            }
        )


class PasswordUserViewSet(UserViewSet):
    """Les routes mot de passe de djoser, fermées quand ProConnect est exigé de tous : un
    mot de passe n'y servirait à rien. La réponse est la même pour tous les comptes."""

    def _proconnect_required(self):
        return Response(
            {"detail": PROCONNECT_REQUIRED_MESSAGE, "code": PROCONNECT_REQUIRED_CODE},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def reset_password(self, request, *args, **kwargs):
        if is_required_for_all_users():
            return self._proconnect_required()
        return super().reset_password(request, *args, **kwargs)

    def reset_password_confirm(self, request, *args, **kwargs):
        if is_required_for_all_users():
            return self._proconnect_required()
        return super().reset_password_confirm(request, *args, **kwargs)
