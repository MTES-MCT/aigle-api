"""Connexion ProConnect (OpenID Connect, flux « authorization code » + PKCE).

Le front porte la redirect URI : ProConnect y renvoie `code`, `state` et `iss`, que le
front transmet à l'API avec le `flow` reçu au départ. Ce `flow` signé contient le
`state`, le `nonce` et le `code_verifier` : l'API reste sans session, et le front le garde
dans son sessionStorage, ce qui lie le retour de ProConnect à l'onglet qui a lancé la
connexion.

Tout compte AIGLE existant et actif peut se connecter avec ProConnect, par son adresse.
Qui doit le faire (requires_proconnect), dès que la configuration est complète :
- les super-administrateurs, toujours. Ils ont deux clés : le rôle SUPER_ADMIN et
  l'adresse dans PROCONNECT_SUPER_ADMIN_EMAILS ; l'une sans l'autre bloque le compte ;
- tout le monde, quand un super-administrateur l'active (ProConnectSettings).
Pour eux le mot de passe est refusé, ainsi que les jetons émis sans ProConnect
(core/utils/authentication.py).
"""

import base64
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

from core.models.proconnect_settings import PROCONNECT_SETTINGS_ID, ProConnectSettings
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
PROCONNECT_REQUIRED_MESSAGE = "La connexion à AIGLE se fait avec ProConnect."
PROCONNECT_REQUIRED_CODE = "PROCONNECT_REQUIRED"


class ProConnectErrorCode:
    UNAVAILABLE = "PROCONNECT_UNAVAILABLE"
    FAILED = "PROCONNECT_FAILED"
    # Super-administrateur à qui manque le rôle ou l'adresse dans la liste.
    NOT_ALLOWED = "PROCONNECT_NOT_ALLOWED"
    NO_ACCOUNT = "PROCONNECT_NO_ACCOUNT"
    ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"
    ACCOUNT_DEACTIVATED = "ACCOUNT_DEACTIVATED"


class ProConnectError(Exception):
    def __init__(self, message: str, code: str, status_code: int):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        # Compte refusé après une connexion ProConnect réussie : sans fin de session,
        # le bouton reconnecterait au même compte ProConnect sans rien demander.
        self.logout_url: Optional[str] = None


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


def is_super_admin_account(user: User) -> bool:
    """Le rôle SUPER_ADMIN ou une adresse de la liste : l'un sans l'autre ne se connecte plus."""
    return (
        user.user_role == UserRole.SUPER_ADMIN
        or user.email.lower() in settings.PROCONNECT_SUPER_ADMIN_EMAILS
    )


def is_required_for_all_users_setting() -> bool:
    """Le choix des super-administrateurs, qu'il prenne effet ou non (ProConnect configuré).

    Lu en base à chaque appel, sans cache : l'activer ferme les sessions par mot de passe
    à la requête suivante, sur tous les workers."""
    return bool(
        ProConnectSettings.objects.filter(id=PROCONNECT_SETTINGS_ID)
        .values_list("required_for_all_users", flat=True)
        .first()
    )


def is_required_for_all_users() -> bool:
    return is_enabled() and is_required_for_all_users_setting()


def requires_proconnect(user: User) -> bool:
    if not is_enabled():
        return False

    return is_super_admin_account(user) or is_required_for_all_users_setting()


def is_proconnect_token(token: Token) -> bool:
    return token.get(LOGIN_METHOD_CLAIM) == PROCONNECT_LOGIN_METHOD


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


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


def check_optional_claims(claims: dict, config: ProConnectConfig) -> None:
    """iss et aud d'une réponse userinfo signée : facultatifs, vérifiés s'ils y sont."""
    if "iss" in claims and claims["iss"] != config.issuer:
        raise failed(f"iss {claims['iss']!r} dans le userinfo")

    if "aud" in claims:
        audiences = (
            claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        )
        if config.client_id not in audiences:
            raise failed(f"aud {claims['aud']!r} dans le userinfo")


def check_authorized_party(claims: dict, config: ProConnectConfig) -> None:
    """OIDC Core 3.1.3.7 : un id_token pour plusieurs clients doit nous désigner par azp."""
    audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
    azp = claims.get("azp")
    if (len(audiences) > 1 or azp is not None) and azp != config.client_id:
        raise failed(f"azp {azp!r} pour aud {claims['aud']!r}")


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
    def status() -> dict:
        """Ce que la page de connexion propose : rien ne dit qui est super-administrateur."""
        enabled = is_enabled()
        return {
            "enabled": enabled,
            "required_for_all_users": enabled and is_required_for_all_users_setting(),
        }

    @staticmethod
    def get_settings() -> dict:
        config, problem = read_config()
        stored = ProConnectSettings.objects.filter(id=PROCONNECT_SETTINGS_ID).first()
        return {
            "required_for_all_users": bool(stored and stored.required_for_all_users),
            "enabled": problem is None,
            "configuration_problem": problem,
            "super_admin_emails_count": len(config.super_admin_emails),
            "updated_at": stored.updated_at if stored else None,
        }

    @staticmethod
    def set_required_for_all_users(required: bool, user: Optional[User]) -> dict:
        if required:
            # Sans configuration le réglage serait sans effet, et prendrait effet sans
            # prévenir le jour où elle serait complétée.
            problem = read_config()[1]
            if problem:
                raise ValueError(
                    "ProConnect n'est pas configuré sur ce serveur : impossible de "
                    f"l'exiger pour tous ({problem})."
                )

        ProConnectSettings.objects.update_or_create(
            id=PROCONNECT_SETTINGS_ID,
            defaults={"required_for_all_users": required},
        )
        logger.warning(
            "ProConnect %s pour tous les utilisateurs, par %s",
            "exigé" if required else "n'est plus exigé",
            user.email if user else "la ligne de commande",
        )
        return ProConnectService.get_settings()

    @staticmethod
    def start() -> dict:
        """URL d'autorisation ProConnect, et le `flow` que le front rendra au retour."""
        config = get_config()
        metadata = get_metadata(config)

        flow = {
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
        }
        params = {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "scope": SCOPE,
            "state": flow["state"],
            "nonce": flow["nonce"],
        }

        # PKCE (RFC 7636), annoncé par ProConnect : un code intercepté ne s'échange pas
        # sans le verifier, qui ne passe jamais par l'URL.
        if "S256" in metadata.get("code_challenge_methods_supported", []):
            flow["code_verifier"] = secrets.token_urlsafe(64)
            params["code_challenge"] = pkce_challenge(flow["code_verifier"])
            params["code_challenge_method"] = "S256"

        return {
            "authorization_url": f"{metadata['authorization_endpoint']}?{urlencode(params)}",
            "flow": signing.dumps(flow, salt=FLOW_SALT),
        }

    @staticmethod
    def login(
        code: str, state: str, flow: str, iss: Optional[str] = None
    ) -> ProConnectLogin:
        config = get_config()

        try:
            expected = signing.loads(flow, salt=FLOW_SALT, max_age=FLOW_MAX_AGE_SECONDS)
        except signing.BadSignature as error:
            # SignatureExpired en hérite : une connexion entamée il y a trop longtemps.
            raise failed(f"flow invalide ou expiré : {error}") from error

        if not same(state, expected["state"]):
            raise failed("state différent de celui du flow")

        # RFC 9207, contre la confusion entre fournisseurs : vérifié dès qu'il est rendu.
        if iss and iss != config.issuer:
            raise failed(f"iss {iss!r} au retour de ProConnect")

        metadata = get_metadata(config)
        tokens = ProConnectService._exchange_code(
            config, metadata, code, expected.get("code_verifier")
        )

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
        check_authorized_party(id_claims, config)

        userinfo = ProConnectService._get_userinfo(config, metadata, access_token)
        if userinfo.get("sub") != id_claims["sub"]:
            raise failed("sub du userinfo différent de celui de l'id_token")

        email = (userinfo.get("email") or "").strip()
        try:
            user = ProConnectService._get_allowed_user(config, email, userinfo)
        except ProConnectError as error:
            error.logout_url = ProConnectService._logout_url(config, metadata, id_token)
            raise

        refresh = RefreshToken.for_user(user)
        # Avant d'en tirer l'access token, qui reprend les claims du refresh.
        refresh[LOGIN_METHOD_CLAIM] = PROCONNECT_LOGIN_METHOD
        update_last_login(None, user)
        logger.info(
            "Connexion ProConnect de %s (idp_id=%s, acr=%s)",
            user.email,
            id_claims.get("idp_id"),
            id_claims.get("acr"),
        )

        return ProConnectLogin(
            access=str(refresh.access_token),
            refresh=str(refresh),
            logout_url=ProConnectService._logout_url(config, metadata, id_token),
        )

    @staticmethod
    def _exchange_code(
        config: ProConnectConfig,
        metadata: dict,
        code: str,
        code_verifier: Optional[str],
    ) -> dict:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.redirect_uri,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
        }
        if code_verifier:
            data["code_verifier"] = code_verifier

        try:
            response = requests.post(
                metadata["token_endpoint"], data=data, timeout=HTTP_TIMEOUT_SECONDS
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
    def _get_userinfo(
        config: ProConnectConfig, metadata: dict, access_token: str
    ) -> dict:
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
            claims = decode_jwt(
                metadata,
                response.text,
                options={"verify_aud": False, "verify_iss": False, "require": ["sub"]},
            )
            check_optional_claims(claims, config)
            return claims

        try:
            return response.json()
        except ValueError as error:
            raise unavailable(f"userinfo : {error}") from error

    @staticmethod
    def _find_user(email: str) -> Optional[User]:
        if not email:
            return None

        user = User.objects.filter(email=email, deleted=False).first()
        if user is not None:
            return user

        # L'unicité de l'email en base respecte la casse : deux comptes ne différant que
        # par elle laissent le choix ambigu, aucun n'est pris.
        matches = list(User.objects.filter(email__iexact=email, deleted=False)[:2])
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _get_allowed_user(config: ProConnectConfig, email: str, userinfo: dict) -> User:
        user = ProConnectService._find_user(email)
        listed = email.lower() in config.super_admin_emails

        def refuse(reason: str, message: str, code: str) -> ProConnectError:
            logger.warning(
                "Connexion ProConnect refusée pour %r (idp_id=%s) : %s",
                email,
                userinfo.get("idp_id"),
                reason,
            )
            return ProConnectError(message, code, status.HTTP_403_FORBIDDEN)

        if user is None:
            raise refuse(
                "aucun compte",
                "Aucun compte AIGLE n'est associé à l'adresse de ce compte ProConnect.",
                ProConnectErrorCode.NO_ACCOUNT,
            )

        # Les deux clés d'un super-administrateur, ou aucune : un compte promu sans être
        # ajouté à la liste du serveur (ou l'inverse) est bloqué, pas rétrogradé.
        if (user.user_role == UserRole.SUPER_ADMIN) != listed:
            raise refuse(
                f"rôle {user.user_role}, adresse "
                f"{'présente dans' if listed else 'absente de'} "
                "PROCONNECT_SUPER_ADMIN_EMAILS",
                "Ce compte de super-administrateur n'est pas autorisé sur ce serveur.",
                ProConnectErrorCode.NOT_ALLOWED,
            )

        if not user.is_active:
            raise refuse(
                "compte inactif",
                "Ce compte est inactif.",
                ProConnectErrorCode.ACCOUNT_INACTIVE,
            )

        if user.user_role == UserRole.DEACTIVATED:
            raise refuse(
                "compte désactivé",
                "Votre compte est désactivé.",
                ProConnectErrorCode.ACCOUNT_DEACTIVATED,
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
