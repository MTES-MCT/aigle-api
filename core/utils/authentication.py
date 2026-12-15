"""Qui peut s'authentifier, et comment.

ProConnect obligatoire (core.services.proconnect.requires_proconnect) : deux portes à
fermer, le mot de passe (POST /auth/jwt/create/, via authenticate()) et les jetons déjà
émis sans ProConnect, qui resteraient valables et se renouvelleraient indéfiniment. Le
refresh est refusé de même dans core/serializers/auth.py.

Un compte supprimé (soft delete) ne s'authentifie plus du tout : ni mot de passe, ni
jeton émis avant sa suppression, ni refresh (user_authentication_rule).
"""

from django.contrib.auth.backends import ModelBackend
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import (
    JWTAuthentication as SimpleJWTAuthentication,
)

from core.models.user import UserRole

from core.services.proconnect import (
    PROCONNECT_REQUIRED_MESSAGE,
    is_proconnect_token,
    requires_proconnect,
)


def user_authentication_rule(user) -> bool:
    """SIMPLE_JWT["USER_AUTHENTICATION_RULE"] : émission et refresh des jetons."""
    return (
        user is not None
        and user.is_active
        and not user.deleted
        and user.user_role != UserRole.DEACTIVATED
    )


class PasswordBackend(ModelBackend):
    """Le mot de passe, sauf pour qui doit passer par ProConnect.

    Le hash est calculé avant ce refus (ModelBackend.authenticate) : la réponse ne trahit
    pas, par sa durée, qu'une adresse est celle d'un super-administrateur.
    """

    def user_can_authenticate(self, user):
        return (
            super().user_can_authenticate(user)
            and not user.deleted
            and not requires_proconnect(user)
        )


class JWTAuthentication(SimpleJWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)

        if user.deleted:
            raise AuthenticationFailed("Ce compte a été supprimé.", code="user_deleted")

        if requires_proconnect(user) and not is_proconnect_token(validated_token):
            raise AuthenticationFailed(
                PROCONNECT_REQUIRED_MESSAGE, code="proconnect_required"
            )

        return user
