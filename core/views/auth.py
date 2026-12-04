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
from core.services.proconnect import ProConnectError, ProConnectService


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
    return Response(
        {"detail": error.message, "code": error.code}, status=error.status_code
    )


class ProConnectView(APIView):
    """Empreintes SHA-256 des adresses des super-administrateurs, vide si ProConnect est
    inactif : le formulaire de connexion leur montre le bouton ProConnect à la place du mot
    de passe, sans que le dépôt public ni le front ne contiennent les adresses."""

    permission_classes = [AllowAny]
    authentication_classes = []
    # Chaque affichage du formulaire l'appelle : sous le seau "anon", que partagent les
    # agents derrière une même IP, il épuiserait leurs réinitialisations de mot de passe,
    # et un super-administrateur limité ne verrait plus le bouton. Réponse statique.
    throttle_classes = []

    def get(self, request):
        return Response({"email_hashes": ProConnectService.email_hashes()})


class ProConnectAuthorizeView(APIView):
    """URL où envoyer le navigateur pour se connecter avec ProConnect."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        try:
            return Response(ProConnectService.start())
        except ProConnectError as error:
            return proconnect_error_response(error)


class ProConnectLoginView(APIView):
    """Échange le retour de ProConnect contre la paire de jetons d'une connexion par mot de passe."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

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
