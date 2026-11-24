"""ProConnect obligatoire pour les super-administrateurs, dès qu'il est configuré.

Deux portes à fermer : le mot de passe (POST /auth/jwt/create/, mais aussi la connexion
de l'admin Django, qui passent toutes deux par authenticate()), et les jetons déjà émis
sans ProConnect, qui resteraient valables et se renouvelleraient indéfiniment. Le refresh
est refusé de même dans core/serializers/auth.py.
"""

from django.contrib.auth.backends import ModelBackend
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import (
    JWTAuthentication as SimpleJWTAuthentication,
)

from core.services.proconnect import (
    PROCONNECT_REQUIRED_MESSAGE,
    is_proconnect_token,
    requires_proconnect,
)


class PasswordBackend(ModelBackend):
    """Le mot de passe, sauf pour qui doit passer par ProConnect.

    Le hash est calculé avant ce refus (ModelBackend.authenticate) : la réponse ne trahit
    pas, par sa durée, qu'une adresse est celle d'un super-administrateur.
    """

    def user_can_authenticate(self, user):
        return super().user_can_authenticate(user) and not requires_proconnect(user)


class JWTAuthentication(SimpleJWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)

        if requires_proconnect(user) and not is_proconnect_token(validated_token):
            raise AuthenticationFailed(
                PROCONNECT_REQUIRED_MESSAGE, code="proconnect_required"
            )

        return user
