"""Connexion ProConnect (OpenID Connect, flux « authorization code »).

Le front porte la redirect URI : ProConnect y renvoie `code` et `state`, que le front
transmet à l'API avec le `flow` reçu au départ. Ce `flow` signé contient le `state` et le
`nonce` : l'API reste sans session, et le front le garde dans son sessionStorage, ce qui
lie le retour de ProConnect à l'onglet qui a lancé la connexion.

Obligatoire pour les super-administrateurs, réservé à eux : l'adresse renvoyée par
ProConnect doit figurer dans PROCONNECT_SUPER_ADMIN_EMAILS et son compte avoir le rôle
SUPER_ADMIN. Le mot de passe leur est refusé, ainsi que les jetons émis sans ProConnect
(core/utils/authentication.py), dès que la configuration est complète.
"""

import hashlib
import logging
import secrets
from dataclasses import asdict, dataclass
from typing import Optional
from urllib.parse import urlencode, urlparse

import jwt
import requests
from django.conf import settings
from django.contrib.auth.models import update_last_login
from django.core import signing
from django.core.cache import cache
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken, Token

from core.models.user import User, UserRole

logger = logging.getLogger(__name__)

SCOPE = "openid email"
# Asymétriques seulement : en HS256 la clé serait le client_secret.
SIGNING_ALGORITHMS = ["RS256", "ES256"]
HTTP_TIMEOUT_SECONDS = 5
METADATA_CACHE_TTL_SECONDS = 60 * 60
FLOW_SALT = "core.services.proconnect.flow"
FLOW_MAX_AGE_SECONDS = 10 * 60
# Les horloges de ProConnect et de l'API peuvent différer de quelques secondes.
CLOCK_LEEWAY_SECONDS = 30
# Marque les jetons d'une connexion ProConnect ; les rotations du refresh la conservent.
LOGIN_METHOD_CLAIM = "login_method"
PROCONNECT_LOGIN_METHOD = "proconnect"
PROCONNECT_REQUIRED_MESSAGE = "Les super-administrateurs se connectent avec ProConnect."


class ProConnectErrorCode:
    UNAVAILABLE = "PROCONNECT_UNAVAILABLE"
    FAILED = "PROCONNECT_FAILED"
    NOT_ALLOWED = "PROCONNECT_NOT_ALLOWED"
    ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"


class ProConnectError(Exception):
    def __init__(self, message: str, code: str, status_code: int):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def unavailable(reason: str) -> ProConnectError:
    logger.error("ProConnect indisponible : %s", reason)
    return ProConnectError(
        "La connexion avec ProConnect est momentanément indisponible.",
        ProConnectErrorCode.UNAVAILABLE,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def failed(reason: str) -> ProConnectError:
    logger.warning("Connexion ProConnect refusée : %s", reason)
    return ProConnectError(
        "La connexion avec ProConnect a échoué. Réessayez.",
        ProConnectErrorCode.FAILED,
        status.HTTP_400_BAD_REQUEST,
    )


@dataclass(frozen=True)
class ProConnectConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    post_logout_redirect_uri: str
    super_admin_emails: tuple[str, ...]


@dataclass(frozen=True)
class ProConnectLogin:
    access: str
    refresh: str
    logout_url: str


def is_integration_issuer(issuer: str) -> bool:
    # fca.integ01.dev-agentconnect.fr (Internet), fca.integ02.agentconnect.rie.gouv.fr (RIE)
    return "integ" in (urlparse(issuer).hostname or "")


def read_config() -> tuple[ProConnectConfig, Optional[str]]:
    """La configuration, et la raison pour laquelle ProConnect est inactif s'il l'est."""
    config = ProConnectConfig(
        issuer=settings.PROCONNECT_ISSUER.rstrip("/"),
        client_id=settings.PROCONNECT_CLIENT_ID,
        client_secret=settings.PROCONNECT_CLIENT_SECRET,
        redirect_uri=settings.PROCONNECT_REDIRECT_URI,
        post_logout_redirect_uri=settings.PROCONNECT_POST_LOGOUT_REDIRECT_URI,
        super_admin_emails=tuple(settings.PROCONNECT_SUPER_ADMIN_EMAILS),
    )

    missing = [name for name, value in asdict(config).items() if not value]
    if missing:
        return config, f"configuration incomplète ({', '.join(missing)})"

    if (
        settings.ENVIRONMENT in ["production", "preprod"]
        and is_integration_issuer(config.issuer)
        and not settings.PROCONNECT_ALLOW_INTEGRATION
    ):
        return config, (
            "plateforme d'intégration refusée hors développement "
            "(PROCONNECT_ALLOW_INTEGRATION=true pour passer outre)"
        )

    return config, None


def get_config() -> ProConnectConfig:
    config, problem = read_config()
    if problem:
        raise unavailable(problem)

    return config


def is_enabled() -> bool:
    """Inactif, rien ne change pour personne : un déploiement sans configuration ne bloque
    pas les super-administrateurs."""
    return read_config()[1] is None


def requires_proconnect(user: User) -> bool:
    """Le rôle SUPER_ADMIN ou une adresse de la liste : l'un sans l'autre ne se connecte plus."""
    if not is_enabled():
        return False

    return (
        user.user_role == UserRole.SUPER_ADMIN
        or user.email.lower() in settings.PROCONNECT_SUPER_ADMIN_EMAILS
    )


def is_proconnect_token(token: Token) -> bool:
    return token.get(LOGIN_METHOD_CLAIM) == PROCONNECT_LOGIN_METHOD


def hash_email(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def same(value, expected: str) -> bool:
    # compare_digest refuse les str non ASCII : value vient du navigateur ou du jeton.
    return secrets.compare_digest(str(value).encode(), expected.encode())


def fetch_json(url: str) -> dict:
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as error:
        raise unavailable(f"{url} : {error}") from error


def get_metadata(config: ProConnectConfig) -> dict:
    cache_key = f"proconnect:metadata:{config.issuer}"
    metadata = cache.get(cache_key)

    if metadata is None:
        metadata = fetch_json(f"{config.issuer}/.well-known/openid-configuration")
        if metadata.get("issuer") != config.issuer:
            raise unavailable(
                f"issuer annoncé {metadata.get('issuer')!r} au lieu de {config.issuer!r}"
            )
        cache.set(cache_key, metadata, METADATA_CACHE_TTL_SECONDS)

    return metadata


def get_signing_key(metadata: dict, token: str):
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError as error:
        raise failed(f"en-tête de jeton illisible : {error}") from error

    jwks_uri = metadata["jwks_uri"]
    cache_key = f"proconnect:jwks:{jwks_uri}"
    jwks = cache.get(cache_key)

    # Une clé inconnue peut venir d'une rotation : le jeu en cache est relu une fois.
    for refresh in [False, True]:
        if jwks is None or refresh:
            jwks = fetch_json(jwks_uri)
            cache.set(cache_key, jwks, METADATA_CACHE_TTL_SECONDS)

        try:
            keys = jwt.PyJWKSet.from_dict(jwks).keys
        except jwt.PyJWTError as error:
            raise unavailable(f"JWKS illisible : {error}") from error

        for key in keys:
            if key.key_id == kid:
                return key.key

    raise failed(f"aucune clé {kid!r} dans le JWKS")


def decode_jwt(metadata: dict, token: str, **kwargs) -> dict:
    try:
        return jwt.decode(
            token,
            get_signing_key(metadata, token),
            algorithms=SIGNING_ALGORITHMS,
            leeway=CLOCK_LEEWAY_SECONDS,
            **kwargs,
        )
    except jwt.PyJWTError as error:
        raise failed(f"jeton invalide : {error}") from error


class ProConnectService:
    @staticmethod
    def email_hashes() -> list[str]:
        """Ce que le front compare à l'adresse saisie : la liste elle-même n'en sort pas."""
        config, problem = read_config()
        if problem:
            return []

        return sorted(hash_email(email) for email in config.super_admin_emails)

    @staticmethod
    def start() -> dict:
        """URL d'autorisation ProConnect, et le `flow` que le front rendra au retour."""
        config = get_config()
        metadata = get_metadata(config)

        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        params = {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "scope": SCOPE,
            "state": state,
            "nonce": nonce,
        }

        return {
            "authorization_url": f"{metadata['authorization_endpoint']}?{urlencode(params)}",
            "flow": signing.dumps({"state": state, "nonce": nonce}, salt=FLOW_SALT),
        }

    @staticmethod
    def login(code: str, state: str, flow: str) -> ProConnectLogin:
        config = get_config()

        try:
            expected = signing.loads(flow, salt=FLOW_SALT, max_age=FLOW_MAX_AGE_SECONDS)
        except signing.BadSignature as error:
            # SignatureExpired en hérite : une connexion entamée il y a trop longtemps.
            raise failed(f"flow invalide ou expiré : {error}") from error

        if not same(state, expected["state"]):
            raise failed("state différent de celui du flow")

        metadata = get_metadata(config)
        tokens = ProConnectService._exchange_code(config, metadata, code)

        id_token = tokens.get("id_token")
        access_token = tokens.get("access_token")
        if not id_token or not access_token:
            raise failed("réponse du token endpoint sans id_token ou access_token")

        id_claims = decode_jwt(
            metadata,
            id_token,
            audience=config.client_id,
            issuer=config.issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
        )
        if not same(id_claims["nonce"], expected["nonce"]):
            raise failed("nonce différent de celui du flow")

        userinfo = ProConnectService._get_userinfo(metadata, access_token)
        if userinfo.get("sub") != id_claims["sub"]:
            raise failed("sub du userinfo différent de celui de l'id_token")

        email = (userinfo.get("email") or "").strip()
        user = ProConnectService._get_allowed_user(config, email, userinfo)

        refresh = RefreshToken.for_user(user)
        # Avant d'en tirer l'access token, qui reprend les claims du refresh.
        refresh[LOGIN_METHOD_CLAIM] = PROCONNECT_LOGIN_METHOD
        update_last_login(None, user)
        logger.info(
            "Connexion ProConnect de %s (idp_id=%s)",
            user.email,
            id_claims.get("idp_id"),
        )

        return ProConnectLogin(
            access=str(refresh.access_token),
            refresh=str(refresh),
            logout_url=ProConnectService._logout_url(config, metadata, id_token),
        )

    @staticmethod
    def _exchange_code(config: ProConnectConfig, metadata: dict, code: str) -> dict:
        try:
            response = requests.post(
                metadata["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": config.redirect_uri,
                    "client_id": config.client_id,
                    "client_secret": config.client_secret,
                },
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as error:
            raise unavailable(f"token endpoint : {error}") from error

        # 400/401 : code déjà utilisé, expiré, ou redirect URI différente de la déclarée.
        if 400 <= response.status_code < 500:
            raise failed(
                f"token endpoint {response.status_code} : {response.text[:200]}"
            )
        if not response.ok:
            raise unavailable(f"token endpoint {response.status_code}")

        try:
            return response.json()
        except ValueError as error:
            raise unavailable(f"token endpoint : {error}") from error

    @staticmethod
    def _get_userinfo(metadata: dict, access_token: str) -> dict:
        try:
            response = requests.get(
                metadata["userinfo_endpoint"],
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
        except requests.RequestException as error:
            raise unavailable(f"userinfo : {error}") from error

        # Signé (application/jwt) dès qu'un algorithme est choisi à la déclaration du
        # service. Le sub, comparé à celui de l'id_token, le rattache à la connexion.
        if response.headers.get("Content-Type", "").startswith("application/jwt"):
            return decode_jwt(
                metadata,
                response.text,
                options={"verify_aud": False, "verify_iss": False, "require": ["sub"]},
            )

        try:
            return response.json()
        except ValueError as error:
            raise unavailable(f"userinfo : {error}") from error

    @staticmethod
    def _get_allowed_user(config: ProConnectConfig, email: str, userinfo: dict) -> User:
        user: Optional[User] = None

        if email.lower() in config.super_admin_emails:
            user = User.objects.filter(email=email, deleted=False).first()
            if user is None:
                # L'unicité de l'email en base respecte la casse : deux comptes ne
                # différant que par elle laissent le choix ambigu, aucun n'est pris.
                matches = list(
                    User.objects.filter(email__iexact=email, deleted=False)[:2]
                )
                user = matches[0] if len(matches) == 1 else None

        if user is None or user.user_role != UserRole.SUPER_ADMIN:
            if email.lower() not in config.super_admin_emails:
                reason = "adresse absente de PROCONNECT_SUPER_ADMIN_EMAILS"
            else:
                reason = "aucun compte" if user is None else f"rôle {user.user_role}"
            logger.warning(
                "Connexion ProConnect refusée pour %r (idp_id=%s) : %s",
                email,
                userinfo.get("idp_id"),
                reason,
            )
            raise ProConnectError(
                "La connexion avec ProConnect est réservée aux super-administrateurs "
                "d'Aigle, et ce compte ProConnect n'en fait pas partie.",
                ProConnectErrorCode.NOT_ALLOWED,
                status.HTTP_403_FORBIDDEN,
            )

        if not user.is_active:
            raise ProConnectError(
                "Ce compte est inactif.",
                ProConnectErrorCode.ACCOUNT_INACTIVE,
                status.HTTP_403_FORBIDDEN,
            )

        return user

    @staticmethod
    def _logout_url(config: ProConnectConfig, metadata: dict, id_token: str) -> str:
        """Fin de session ProConnect, sans quoi le bouton reconnecterait sans rien demander."""
        params = {
            "id_token_hint": id_token,
            "state": secrets.token_urlsafe(32),
            "post_logout_redirect_uri": config.post_logout_redirect_uri,
        }

        return f"{metadata['end_session_endpoint']}?{urlencode(params)}"
