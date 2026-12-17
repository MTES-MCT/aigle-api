"""Connexion ProConnect : ouverte à tout compte, obligatoire pour les super-administrateurs,
et pour tous quand ProConnectSettings.required_for_all_users est activé.

/auth/proconnect/ (ce que propose la page de connexion), /auth/proconnect/authorize/ puis
/auth/proconnect/login/, le refus du mot de passe et des jetons émis sans ProConnect, et
/api/proconnect-settings/.

ProConnect est simulé au niveau HTTP (découverte, JWKS, token, userinfo), avec des jetons
signés par une clé RSA générée pour les tests.
"""

import json
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core import signing
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken

from core.models.proconnect_settings import PROCONNECT_SETTINGS_ID, ProConnectSettings
from core.models.user import User, UserRole
from core.services.proconnect import (
    FLOW_SALT,
    LOGIN_METHOD_CLAIM,
    PROCONNECT_LOGIN_METHOD,
    pkce_challenge,
)
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.users import (
    create_admin,
    create_regular_user,
    create_super_admin,
)

ISSUER = "https://auth.proconnect.test/api/v2"
INTEGRATION_ISSUER = "https://fca.integ01.dev-agentconnect.fr/api/v2"
CLIENT_ID = "aigle-client-id"
REDIRECT_URI = "https://app.aigle.test/login/proconnect/callback"
POST_LOGOUT_REDIRECT_URI = "https://app.aigle.test/login"
CLIENT_SECRET = "aigle-client-secret-long-enough-for-hs256"

PROCONNECT_SETTINGS = {
    "PROCONNECT_ISSUER": ISSUER,
    "PROCONNECT_CLIENT_ID": CLIENT_ID,
    "PROCONNECT_CLIENT_SECRET": CLIENT_SECRET,
    "PROCONNECT_REDIRECT_URI": REDIRECT_URI,
    "PROCONNECT_POST_LOGOUT_REDIRECT_URI": POST_LOGOUT_REDIRECT_URI,
    "PROCONNECT_ALLOW_INTEGRATION": False,
}

SUPER_ADMIN_EMAIL = "super.admin@agriculture.gouv.fr"
LISTED_REGULAR_EMAIL = "listed.agent@agriculture.gouv.fr"
PROCONNECT_SETTINGS["PROCONNECT_SUPER_ADMIN_EMAILS"] = [
    SUPER_ADMIN_EMAIL,
    LISTED_REGULAR_EMAIL,
]
PASSWORD = "Str0ng-pass-123"


def generate_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, content_type=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = text if text is not None else json.dumps(payload)
        self.headers = {"Content-Type": content_type or "application/json"}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code}")


class FakeProConnect:
    """Les endpoints ProConnect, tels que le service les appelle via requests."""

    def __init__(self, issuer=ISSUER):
        self.issuer = issuer
        self.key = generate_key()
        self.kid = "key-1"
        self.email = SUPER_ADMIN_EMAIL
        self.sub = "proconnect-sub-1"
        self.nonce = None
        self.id_token_overrides = {}
        self.userinfo_overrides = {}
        self.userinfo_as_jwt = True
        self.token_response = None
        self.pkce = True
        # Le code_challenge de l'URL d'autorisation, que le token endpoint confronte au
        # code_verifier comme le ferait ProConnect.
        self.code_challenge = None
        self.calls = []

    def sign(self, claims, key=None, kid=None):
        return jwt.encode(
            claims,
            key or self.key,
            algorithm="RS256",
            headers={"kid": kid or self.kid},
        )

    def id_token(self):
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": self.sub,
            "iat": now,
            "exp": now + 60,
            "nonce": self.nonce,
            "idp_id": "idp-test",
            **self.id_token_overrides,
        }
        return self.sign({k: v for k, v in claims.items() if v is not None})

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))

        if url == f"{self.issuer}/.well-known/openid-configuration":
            return FakeResponse(
                payload={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/authorize",
                    "token_endpoint": f"{self.issuer}/token",
                    "userinfo_endpoint": f"{self.issuer}/userinfo",
                    "end_session_endpoint": f"{self.issuer}/session/end",
                    "jwks_uri": f"{self.issuer}/jwks",
                    **(
                        {"code_challenge_methods_supported": ["S256"]}
                        if self.pkce
                        else {}
                    ),
                }
            )
        if url == f"{self.issuer}/jwks":
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return FakeResponse(payload={"keys": [{**jwk, "kid": self.kid}]})
        if url == f"{self.issuer}/userinfo":
            claims = {"sub": self.sub, "email": self.email, **self.userinfo_overrides}
            if self.userinfo_as_jwt:
                return FakeResponse(
                    text=self.sign(claims), content_type="application/jwt"
                )
            return FakeResponse(payload=claims)

        return FakeResponse(status_code=404, payload={})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))

        if url == f"{self.issuer}/token":
            if self.token_response is not None:
                return self.token_response
            verifier = kwargs["data"].get("code_verifier")
            if (self.code_challenge or verifier) and (
                not verifier or pkce_challenge(verifier) != self.code_challenge
            ):
                return FakeResponse(status_code=400, payload={"error": "invalid_grant"})
            return FakeResponse(
                payload={"id_token": self.id_token(), "access_token": "pc-access"}
            )

        return FakeResponse(status_code=404, payload={})


@override_settings(**PROCONNECT_SETTINGS)
class ProConnectTestCase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.proconnect = FakeProConnect()
        for method in ["get", "post"]:
            patcher = patch(
                f"core.services.proconnect.requests.{method}",
                side_effect=getattr(self.proconnect, method),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def authorize(self):
        return self.client.get(reverse("proconnect-authorize"))

    def start(self):
        """Lance une connexion : (state, flow), le nonce étant confié au faux ProConnect."""
        response = self.authorize()
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        params = parse_qs(urlparse(response.data["authorization_url"]).query)
        self.proconnect.nonce = params["nonce"][0]
        self.proconnect.code_challenge = params.get("code_challenge", [None])[0]

        return params["state"][0], response.data["flow"]

    def login(self, state=None, flow=None, code="pc-code", **extra):
        started_state, started_flow = self.start()
        return self.client.post(
            reverse("proconnect-login"),
            {
                "code": code,
                "state": state or started_state,
                "flow": flow or started_flow,
                **extra,
            },
            format="json",
        )

    def assertRefused(self, response, status_code, code):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertEqual(response.data["code"], code)
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)


class ProConnectAuthorizeTests(ProConnectTestCase):
    def test_authorization_url_carries_the_oidc_parameters(self):
        response = self.authorize()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        url = urlparse(response.data["authorization_url"])
        self.assertEqual(
            f"{url.scheme}://{url.netloc}{url.path}", f"{ISSUER}/authorize"
        )

        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        self.assertEqual(params["response_type"], "code")
        self.assertEqual(params["client_id"], CLIENT_ID)
        self.assertEqual(params["redirect_uri"], REDIRECT_URI)
        self.assertEqual(params["scope"], "openid email")
        # ProConnect exige 32 caractères au moins, et refuse tout paramètre inconnu.
        self.assertGreaterEqual(len(params["state"]), 32)
        self.assertGreaterEqual(len(params["nonce"]), 32)
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertEqual(
            set(params),
            {
                "response_type",
                "client_id",
                "redirect_uri",
                "scope",
                "state",
                "nonce",
                "code_challenge",
                "code_challenge_method",
            },
        )

    def test_flow_holds_the_state_nonce_and_pkce_verifier_of_the_url(self):
        response = self.authorize()

        params = parse_qs(urlparse(response.data["authorization_url"]).query)
        flow = signing.loads(response.data["flow"], salt=FLOW_SALT)
        self.assertEqual(flow["state"], params["state"][0])
        self.assertEqual(flow["nonce"], params["nonce"][0])
        # RFC 7636 : 43 à 128 caractères, et seul son empreinte passe par l'URL.
        self.assertTrue(43 <= len(flow["code_verifier"]) <= 128)
        self.assertEqual(
            pkce_challenge(flow["code_verifier"]), params["code_challenge"][0]
        )
        self.assertNotIn(flow["code_verifier"], response.data["authorization_url"])

    def test_no_pkce_when_proconnect_does_not_announce_it(self):
        self.proconnect.pkce = False

        response = self.authorize()

        params = parse_qs(urlparse(response.data["authorization_url"]).query)
        self.assertNotIn("code_challenge", params)
        self.assertNotIn(
            "code_verifier", signing.loads(response.data["flow"], salt=FLOW_SALT)
        )

    def test_each_start_draws_a_new_state(self):
        first = self.authorize().data["flow"]
        second = self.authorize().data["flow"]

        self.assertNotEqual(
            signing.loads(first, salt=FLOW_SALT)["state"],
            signing.loads(second, salt=FLOW_SALT)["state"],
        )

    def test_response_is_camel_cased(self):
        self.assertIn("authorizationUrl", self.authorize().json())

    def test_discovery_is_cached(self):
        self.authorize()
        self.authorize()

        discovery_calls = [
            call for call in self.proconnect.calls if "well-known" in call[1]
        ]
        self.assertEqual(len(discovery_calls), 1)

    @override_settings(PROCONNECT_CLIENT_SECRET="")
    def test_unavailable_when_not_configured(self):
        response = self.authorize()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["code"], "PROCONNECT_UNAVAILABLE")
        self.assertEqual(self.proconnect.calls, [])

    def test_unavailable_when_discovery_announces_another_issuer(self):
        with patch(
            "core.services.proconnect.requests.get",
            return_value=FakeResponse(payload={"issuer": "https://evil.test/api/v2"}),
        ):
            response = self.authorize()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_unavailable_when_proconnect_is_unreachable(self):
        with patch(
            "core.services.proconnect.requests.get",
            side_effect=requests.ConnectionError("down"),
        ):
            response = self.authorize()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)


@override_settings(PROCONNECT_ISSUER=INTEGRATION_ISSUER)
class ProConnectIntegrationPlatformTests(ProConnectTestCase):
    """La plateforme d'intégration laisse n'importe qui se créer un compte à n'importe quelle adresse."""

    def setUp(self):
        super().setUp()
        self.proconnect.issuer = INTEGRATION_ISSUER

    @override_settings(ENVIRONMENT="development")
    def test_allowed_in_development(self):
        self.assertEqual(self.authorize().status_code, status.HTTP_200_OK)

    def test_refused_in_preprod_and_production(self):
        for environment in ["preprod", "production"]:
            with self.subTest(environment=environment), override_settings(
                ENVIRONMENT=environment
            ):
                response = self.authorize()

                self.assertEqual(
                    response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
                )

    @override_settings(ENVIRONMENT="preprod", PROCONNECT_ALLOW_INTEGRATION=True)
    def test_allowed_when_explicitly_enabled(self):
        self.assertEqual(self.authorize().status_code, status.HTTP_200_OK)


class ProConnectLoginTests(ProConnectTestCase):
    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email=SUPER_ADMIN_EMAIL)

    def test_super_admin_gets_a_working_token_pair(self):
        response = self.login()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {response.data['access']}")
        me = self.client.get("/api/users/me/")
        self.assertEqual(me.status_code, status.HTTP_200_OK)
        self.assertEqual(me.data["uuid"], str(self.super_admin.uuid))

        refreshed = self.client.post(
            reverse("jwt-refresh"), {"refresh": response.data["refresh"]}, format="json"
        )
        self.assertEqual(refreshed.status_code, status.HTTP_200_OK)
        # La rotation garde la marque ProConnect : la session se renouvelle.
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {refreshed.data['access']}")
        self.assertEqual(self.client.get("/api/users/me/").status_code, 200)
        again = self.client.post(
            reverse("jwt-refresh"),
            {"refresh": refreshed.data["refresh"]},
            format="json",
        )
        self.assertEqual(again.status_code, status.HTTP_200_OK)

    def test_login_updates_last_login(self):
        self.assertIsNone(self.super_admin.last_login)

        self.login()

        self.super_admin.refresh_from_db()
        self.assertIsNotNone(self.super_admin.last_login)

    def test_logout_url_ends_the_proconnect_session(self):
        response = self.login()

        url = urlparse(response.data["logout_url"])
        self.assertEqual(
            f"{url.scheme}://{url.netloc}{url.path}", f"{ISSUER}/session/end"
        )
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        self.assertEqual(params["post_logout_redirect_uri"], POST_LOGOUT_REDIRECT_URI)
        self.assertGreaterEqual(len(params["state"]), 32)
        claims = jwt.decode(
            params["id_token_hint"], options={"verify_signature": False}
        )
        self.assertEqual(claims["sub"], self.proconnect.sub)
        self.assertIn("logoutUrl", response.json())

    def test_email_is_matched_whatever_its_case(self):
        self.proconnect.email = SUPER_ADMIN_EMAIL.upper()

        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_unsigned_json_userinfo_is_accepted(self):
        self.proconnect.userinfo_as_jwt = False

        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_exchange_sends_the_registered_redirect_uri(self):
        with patch(
            "core.services.proconnect.requests.post", side_effect=self.proconnect.post
        ) as post:
            self.login(code="the-code")

        data = post.call_args.kwargs["data"]
        self.assertEqual(
            pkce_challenge(data["code_verifier"]), self.proconnect.code_challenge
        )
        self.assertEqual(data["grant_type"], "authorization_code")
        self.assertEqual(data["code"], "the-code")
        self.assertEqual(data["redirect_uri"], REDIRECT_URI)
        self.assertEqual(data["client_id"], CLIENT_ID)
        self.assertEqual(data["client_secret"], CLIENT_SECRET)

    def test_rotated_signing_key_is_fetched_again(self):
        # Met en cache le JWKS qui ne connaît que la première clé.
        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

        self.proconnect.key = generate_key()
        self.proconnect.kid = "key-2"

        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_regular_and_admin_users_log_in_too(self):
        for user in [
            create_regular_user(email="agent@herault.gouv.fr"),
            create_admin(email="admin@herault.gouv.fr"),
        ]:
            with self.subTest(user_role=user.user_role):
                self.proconnect.email = user.email

                response = self.login()

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.client.credentials(
                    HTTP_AUTHORIZATION=f"JWT {response.data['access']}"
                )
                me = self.client.get("/api/users/me/")
                self.assertEqual(me.data["uuid"], str(user.uuid))
                self.client.credentials()

    def test_deactivated_user_is_refused(self):
        user = create_regular_user(email="agent@herault.gouv.fr")
        User.objects.filter(pk=user.pk).update(user_role=UserRole.DEACTIVATED)
        self.proconnect.email = user.email

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "ACCOUNT_DEACTIVATED"
        )

    def test_refused_account_gets_a_proconnect_logout_url(self):
        """Sans quoi le bouton le reconnecterait au même compte ProConnect, en boucle."""
        self.proconnect.email = "inconnu@agriculture.gouv.fr"

        response = self.login()

        url = urlparse(response.data["logout_url"])
        self.assertEqual(
            f"{url.scheme}://{url.netloc}{url.path}", f"{ISSUER}/session/end"
        )

    def test_pkce_verifier_must_match(self):
        state, _ = self.start()
        flow = signing.dumps(
            {
                "state": state,
                "nonce": self.proconnect.nonce,
                "code_verifier": "v" * 64,
            },
            salt=FLOW_SALT,
        )

        self.assertRefused(
            self.login(state=state, flow=flow),
            status.HTTP_400_BAD_REQUEST,
            "PROCONNECT_FAILED",
        )

    def test_flow_from_before_pkce_still_logs_in(self):
        """Une connexion lancée avant le déploiement, sans code_challenge ni verifier."""
        self.proconnect.pkce = False

        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_matching_iss_is_accepted(self):
        self.assertEqual(self.login(iss=ISSUER).status_code, status.HTTP_200_OK)

    def test_iss_of_another_provider_is_refused_before_any_exchange(self):
        response = self.login(iss="https://evil.test/api/v2")

        self.assertRefused(response, status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED")
        self.assertNotIn(("POST", f"{ISSUER}/token"), self.proconnect.calls)

    def test_id_token_for_several_clients_must_name_us_as_azp(self):
        for overrides in [
            {"aud": [CLIENT_ID, "another-client"]},
            {"aud": [CLIENT_ID, "another-client"], "azp": "another-client"},
            {"azp": "another-client"},
        ]:
            with self.subTest(overrides=overrides):
                self.proconnect.id_token_overrides = overrides

                self.assertRefused(
                    self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
                )

        self.proconnect.id_token_overrides = {
            "aud": [CLIENT_ID, "another-client"],
            "azp": CLIENT_ID,
        }
        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_signed_userinfo_for_another_client_or_issuer_is_refused(self):
        for overrides in [
            {"aud": "another-client"},
            {"iss": "https://evil.test/api/v2"},
        ]:
            with self.subTest(overrides=overrides):
                self.proconnect.userinfo_overrides = overrides

                self.assertRefused(
                    self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
                )

        self.proconnect.userinfo_overrides = {"aud": CLIENT_ID, "iss": ISSUER}
        self.assertEqual(self.login().status_code, status.HTTP_200_OK)

    def test_listed_email_without_the_super_admin_role_is_refused(self):
        create_regular_user(email=LISTED_REGULAR_EMAIL)
        self.proconnect.email = LISTED_REGULAR_EMAIL

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NOT_ALLOWED"
        )

    def test_super_admin_missing_from_the_list_is_refused(self):
        create_super_admin(email="unlisted.super@agriculture.gouv.fr")
        self.proconnect.email = "unlisted.super@agriculture.gouv.fr"

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NOT_ALLOWED"
        )

    def test_unknown_email_is_refused(self):
        self.proconnect.email = "inconnu@agriculture.gouv.fr"

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NO_ACCOUNT"
        )

    def test_missing_email_is_refused(self):
        self.proconnect.userinfo_overrides = {"email": None}

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NO_ACCOUNT"
        )

    def test_deleted_super_admin_is_refused(self):
        User.objects.filter(pk=self.super_admin.pk).update(deleted=True)

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NO_ACCOUNT"
        )

    def test_inactive_super_admin_is_refused(self):
        User.objects.filter(pk=self.super_admin.pk).update(is_active=False)

        self.assertRefused(self.login(), status.HTTP_403_FORBIDDEN, "ACCOUNT_INACTIVE")

    def test_emails_differing_only_by_case_are_ambiguous(self):
        create_regular_user(email=SUPER_ADMIN_EMAIL.upper())
        self.proconnect.email = SUPER_ADMIN_EMAIL.title()

        self.assertRefused(
            self.login(), status.HTTP_403_FORBIDDEN, "PROCONNECT_NO_ACCOUNT"
        )

    def test_another_tab_state_is_refused_before_any_exchange(self):
        response = self.login(state="x" * 43)

        self.assertRefused(response, status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED")
        self.assertNotIn(("POST", f"{ISSUER}/token"), self.proconnect.calls)

    def test_forged_flow_is_refused(self):
        state, _ = self.start()
        forged = signing.dumps(
            {"state": state, "nonce": self.proconnect.nonce}, salt="another-salt"
        )

        self.assertRefused(
            self.login(state=state, flow=forged),
            status.HTTP_400_BAD_REQUEST,
            "PROCONNECT_FAILED",
        )

    def test_expired_flow_is_refused(self):
        state, flow = self.start()

        with patch("core.services.proconnect.FLOW_MAX_AGE_SECONDS", -1):
            response = self.client.post(
                reverse("proconnect-login"),
                {"code": "pc-code", "state": state, "flow": flow},
                format="json",
            )

        self.assertRefused(response, status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED")

    def test_non_ascii_state_is_refused(self):
        self.assertRefused(
            self.login(state="état-é"), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_id_token_with_another_nonce_is_refused(self):
        self.proconnect.id_token_overrides = {"nonce": "n" * 43}

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_id_token_for_another_client_is_refused(self):
        self.proconnect.id_token_overrides = {"aud": "another-client"}

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_id_token_from_another_issuer_is_refused(self):
        self.proconnect.id_token_overrides = {"iss": "https://evil.test/api/v2"}

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_expired_id_token_is_refused(self):
        self.proconnect.id_token_overrides = {"exp": int(time.time()) - 3600}

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_id_token_signed_by_another_key_is_refused(self):
        original_sign = self.proconnect.sign
        attacker_key = generate_key()

        def sign_id_token_with_attacker_key(claims, key=None, kid=None):
            if "nonce" in claims:
                return original_sign(claims, key=attacker_key)
            return original_sign(claims)

        self.proconnect.sign = sign_id_token_with_attacker_key

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_hs256_id_token_signed_with_the_client_secret_is_refused(self):
        state, flow = self.start()
        now = int(time.time())
        forged = jwt.encode(
            {
                "iss": ISSUER,
                "aud": CLIENT_ID,
                "sub": self.proconnect.sub,
                "iat": now,
                "exp": now + 60,
                "nonce": self.proconnect.nonce,
            },
            CLIENT_SECRET,
            algorithm="HS256",
            headers={"kid": self.proconnect.kid},
        )
        self.proconnect.token_response = FakeResponse(
            payload={"id_token": forged, "access_token": "pc-access"}
        )

        response = self.client.post(
            reverse("proconnect-login"),
            {"code": "pc-code", "state": state, "flow": flow},
            format="json",
        )

        self.assertRefused(response, status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED")

    def test_userinfo_of_another_user_is_refused(self):
        self.proconnect.userinfo_overrides = {"sub": "proconnect-sub-2"}

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_rejected_code_is_refused(self):
        self.proconnect.token_response = FakeResponse(
            status_code=400, payload={"error": "invalid_grant"}
        )

        self.assertRefused(
            self.login(), status.HTTP_400_BAD_REQUEST, "PROCONNECT_FAILED"
        )

    def test_token_endpoint_down_is_unavailable(self):
        self.proconnect.token_response = FakeResponse(status_code=502, payload={})

        self.assertRefused(
            self.login(), status.HTTP_503_SERVICE_UNAVAILABLE, "PROCONNECT_UNAVAILABLE"
        )

    def test_missing_fields_are_rejected(self):
        response = self.client.post(reverse("proconnect-login"), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            set(response.data), {"code", "state", "flow"}, "chaque champ manquant"
        )
        self.assertEqual(self.proconnect.calls, [])


def password_era_tokens(user):
    """Les jetons d'une connexion par mot de passe, d'avant l'obligation."""
    refresh = RefreshToken.for_user(user)
    return str(refresh.access_token), str(refresh)


def proconnect_tokens(user):
    refresh = RefreshToken.for_user(user)
    refresh[LOGIN_METHOD_CLAIM] = PROCONNECT_LOGIN_METHOD
    return str(refresh.access_token), str(refresh)


def require_proconnect_for_all_users(required=True):
    ProConnectSettings.objects.update_or_create(
        id=PROCONNECT_SETTINGS_ID, defaults={"required_for_all_users": required}
    )


@override_settings(**PROCONNECT_SETTINGS)
class ProConnectStatusTests(BaseAPITestCase):
    def status(self):
        response = self.client.get(reverse("proconnect"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()

    def test_super_admins_only_by_default(self):
        self.assertEqual(self.status(), {"enabled": True, "requiredForAllUsers": False})

    def test_required_for_all_users(self):
        require_proconnect_for_all_users()

        self.assertEqual(self.status(), {"enabled": True, "requiredForAllUsers": True})

    def test_names_no_account(self):
        """Ni adresse ni empreinte : rien ne désigne un super-administrateur."""
        body = self.client.get(reverse("proconnect")).content.decode()

        self.assertNotIn("@", body)
        self.assertNotIn("Hashes", body)

    @override_settings(PROCONNECT_CLIENT_ID="")
    def test_off_when_not_configured_whatever_the_setting(self):
        require_proconnect_for_all_users()

        self.assertEqual(
            self.status(), {"enabled": False, "requiredForAllUsers": False}
        )

    @override_settings(PROCONNECT_SUPER_ADMIN_EMAILS=[])
    def test_empty_list_leaves_proconnect_inactive(self):
        self.assertFalse(self.status()["enabled"])
        self.assertEqual(
            self.client.get(reverse("proconnect-authorize")).status_code,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    def test_ignores_a_stale_or_bogus_token(self):
        self.client.credentials(HTTP_AUTHORIZATION="JWT not-a-token")

        self.assertEqual(self.client.get(reverse("proconnect")).status_code, 200)


@override_settings(**PROCONNECT_SETTINGS)
class SuperAdminPasswordRefusedTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(
            email=SUPER_ADMIN_EMAIL, password=PASSWORD
        )

    def password_login(self, email):
        return self.client.post(
            reverse("jwt-create"), {"email": email, "password": PASSWORD}, format="json"
        )

    def test_listed_super_admin_cannot_use_a_password(self):
        response = self.password_login(SUPER_ADMIN_EMAIL)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Le même refus qu'un mauvais mot de passe : rien ne désigne un super-administrateur.
        self.assertEqual(response.data["code"], "INVALID_CREDENTIALS")
        self.assertNotIn("access", response.data)

    def test_super_admin_role_missing_from_the_list_cannot_either(self):
        create_super_admin(
            email="unlisted.super@agriculture.gouv.fr", password=PASSWORD
        )

        response = self.password_login("unlisted.super@agriculture.gouv.fr")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_listed_email_cannot_either_whatever_its_role(self):
        create_regular_user(email=LISTED_REGULAR_EMAIL, password=PASSWORD)

        response = self.password_login(LISTED_REGULAR_EMAIL)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_other_users_still_log_in_with_their_password(self):
        for user in [
            create_regular_user(email="agent@herault.gouv.fr", password=PASSWORD),
            create_admin(email="admin@herault.gouv.fr", password=PASSWORD),
        ]:
            with self.subTest(user_role=user.user_role):
                response = self.password_login(user.email)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.client.credentials(
                    HTTP_AUTHORIZATION=f"JWT {response.data['access']}"
                )
                self.assertEqual(self.client.get("/api/users/me/").status_code, 200)

    @override_settings(PROCONNECT_CLIENT_SECRET="")
    def test_super_admin_keeps_the_password_while_proconnect_is_not_configured(self):
        self.assertEqual(
            self.password_login(SUPER_ADMIN_EMAIL).status_code, status.HTTP_200_OK
        )

    def test_the_django_admin_is_not_served(self):
        self.assertEqual(
            self.client.get("/admin/login/").status_code, status.HTTP_404_NOT_FOUND
        )


@override_settings(**PROCONNECT_SETTINGS)
class SuperAdminTokenTests(BaseAPITestCase):
    """Une session ouverte par mot de passe avant l'obligation est coupée."""

    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email=SUPER_ADMIN_EMAIL)

    def me(self, access):
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")
        return self.client.get("/api/users/me/")

    def refresh(self, refresh):
        return self.client.post(
            reverse("jwt-refresh"), {"refresh": refresh}, format="json"
        )

    def test_password_era_access_token_of_a_super_admin_is_refused(self):
        access, _ = password_era_tokens(self.super_admin)

        response = self.me(access)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data["detail"].code, "proconnect_required")

    def test_password_era_refresh_token_of_a_super_admin_is_refused(self):
        _, refresh = password_era_tokens(self.super_admin)

        response = self.refresh(refresh)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn("access", response.data)

    def test_proconnect_tokens_of_a_super_admin_are_accepted(self):
        access, refresh = proconnect_tokens(self.super_admin)

        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
        self.assertEqual(self.refresh(refresh).status_code, status.HTTP_200_OK)

    def test_forged_claim_without_the_signing_key_is_refused(self):
        access, _ = password_era_tokens(self.super_admin)
        claims = jwt.decode(access, options={"verify_signature": False})
        forged = jwt.encode(
            {**claims, LOGIN_METHOD_CLAIM: PROCONNECT_LOGIN_METHOD},
            "not-the-secret-key-but-long-enough-for-hs256",
            algorithm="HS256",
        )

        self.assertEqual(self.me(forged).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_user_promoted_to_super_admin_loses_the_password_session(self):
        user = create_regular_user(email="agent@herault.gouv.fr")
        access, refresh = password_era_tokens(user)
        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)

        User.objects.filter(pk=user.pk).update(user_role=UserRole.SUPER_ADMIN)

        self.assertEqual(self.me(access).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self.refresh(refresh).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_other_users_password_tokens_still_work(self):
        for user in [
            create_regular_user(email="agent@herault.gouv.fr"),
            create_admin(email="admin@herault.gouv.fr"),
        ]:
            with self.subTest(user_role=user.user_role):
                access, refresh = password_era_tokens(user)

                self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
                self.assertEqual(self.refresh(refresh).status_code, status.HTTP_200_OK)

    @override_settings(PROCONNECT_ISSUER="")
    def test_super_admin_password_tokens_work_while_proconnect_is_not_configured(self):
        access, refresh = password_era_tokens(self.super_admin)

        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
        self.assertEqual(self.refresh(refresh).status_code, status.HTTP_200_OK)


@override_settings(**PROCONNECT_SETTINGS)
class RequiredForAllUsersTests(BaseAPITestCase):
    """ProConnect exigé de tous : le mot de passe et ses sessions ne servent plus à rien."""

    def setUp(self):
        super().setUp()
        self.agent = create_regular_user(
            email="agent@herault.gouv.fr", password=PASSWORD
        )
        self.admin = create_admin(email="admin@herault.gouv.fr", password=PASSWORD)
        require_proconnect_for_all_users()

    def me(self, access):
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")
        return self.client.get("/api/users/me/")

    def refresh(self, refresh):
        return self.client.post(
            reverse("jwt-refresh"), {"refresh": refresh}, format="json"
        )

    def password_login(self, email, password=PASSWORD):
        return self.client.post(
            reverse("jwt-create"), {"email": email, "password": password}, format="json"
        )

    def test_password_is_refused_to_everyone_with_the_same_answer(self):
        for email, password in [
            (self.agent.email, PASSWORD),
            (self.agent.email, "wrong-password"),
            ("nobody@herault.gouv.fr", PASSWORD),
        ]:
            with self.subTest(email=email, password=password):
                response = self.password_login(email, password)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["code"], "PROCONNECT_REQUIRED")
                self.assertNotIn("access", response.data)

    def test_password_is_not_even_checked(self):
        with patch.object(User, "check_password") as check_password:
            self.password_login(self.agent.email)

        check_password.assert_not_called()

    def test_password_sessions_end(self):
        for user in [self.agent, self.admin]:
            with self.subTest(user_role=user.user_role):
                access, refresh = password_era_tokens(user)

                response = self.me(access)
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
                self.assertEqual(response.data["detail"].code, "proconnect_required")
                self.assertEqual(
                    self.refresh(refresh).status_code, status.HTTP_401_UNAUTHORIZED
                )

    def test_proconnect_sessions_go_on(self):
        access, refresh = proconnect_tokens(self.agent)

        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
        self.assertEqual(self.refresh(refresh).status_code, status.HTTP_200_OK)

    def test_password_sessions_work_again_once_disabled(self):
        access, _ = password_era_tokens(self.agent)
        require_proconnect_for_all_users(False)

        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.password_login(self.agent.email).status_code, status.HTTP_200_OK
        )

    @override_settings(PROCONNECT_CLIENT_SECRET="")
    def test_no_effect_while_proconnect_is_not_configured(self):
        access, _ = password_era_tokens(self.agent)

        self.assertEqual(self.me(access).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.password_login(self.agent.email).status_code, status.HTTP_200_OK
        )

    def test_password_reset_is_closed(self):
        with patch("djoser.email.PasswordResetEmail.send") as send:
            response = self.client.post(
                reverse("user-reset-password"),
                {"email": self.agent.email},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["code"], "PROCONNECT_REQUIRED")
        send.assert_not_called()

        response = self.client.post(
            reverse("user-reset-password-confirm"),
            {"uid": "x", "token": "y", "new_password": "N3w-pass-456!"},
            format="json",
        )
        self.assertEqual(response.data["code"], "PROCONNECT_REQUIRED")

    def test_password_reset_opens_again_once_disabled(self):
        require_proconnect_for_all_users(False)

        response = self.client.post(
            reverse("user-reset-password"), {"email": self.agent.email}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


@override_settings(**PROCONNECT_SETTINGS)
class DeletedUserTests(BaseAPITestCase):
    """Un compte supprimé dans l'admin (soft delete) perd tout accès, ProConnect ou non."""

    def setUp(self):
        super().setUp()
        self.agent = create_regular_user(
            email="agent@herault.gouv.fr", password=PASSWORD
        )
        self.password_tokens = password_era_tokens(self.agent)
        self.proconnect_tokens = proconnect_tokens(self.agent)
        User.objects.filter(pk=self.agent.pk).update(deleted=True)

    def test_password_is_refused(self):
        response = self.client.post(
            reverse("jwt-create"),
            {"email": self.agent.email, "password": PASSWORD},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["code"], "INVALID_CREDENTIALS")

    def test_tokens_issued_before_the_deletion_are_refused(self):
        for access, refresh in [self.password_tokens, self.proconnect_tokens]:
            self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")
            self.assertEqual(
                self.client.get("/api/users/me/").status_code,
                status.HTTP_401_UNAUTHORIZED,
            )
            self.client.credentials()
            self.assertEqual(
                self.client.post(
                    reverse("jwt-refresh"), {"refresh": refresh}, format="json"
                ).status_code,
                status.HTTP_401_UNAUTHORIZED,
            )

    @override_settings(PROCONNECT_CLIENT_ID="")
    def test_also_while_proconnect_is_not_configured(self):
        access, _ = self.password_tokens
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")

        self.assertEqual(
            self.client.get("/api/users/me/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )


@override_settings(**PROCONNECT_SETTINGS)
class DeactivatedUserRefreshTests(BaseAPITestCase):
    def test_refresh_is_refused(self):
        agent = create_regular_user(email="agent@herault.gouv.fr")
        _, refresh = proconnect_tokens(agent)
        User.objects.filter(pk=agent.pk).update(user_role=UserRole.DEACTIVATED)

        response = self.client.post(
            reverse("jwt-refresh"), {"refresh": refresh}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


SETTINGS_URL = "/api/proconnect-settings/"


@override_settings(**PROCONNECT_SETTINGS)
class ProConnectSettingsViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.super_admin = create_super_admin(email=SUPER_ADMIN_EMAIL)

    def as_super_admin(self):
        access, _ = proconnect_tokens(self.super_admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")

    def put(self, required):
        return self.client.put(
            SETTINGS_URL, {"requiredForAllUsers": required}, format="json"
        )

    def test_unauthenticated_is_refused(self):
        self.assertEqual(
            self.client.get(SETTINGS_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )
        self.assertEqual(self.put(True).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_admin_and_regular_users_are_refused(self):
        for user in [
            create_regular_user(email="agent@herault.gouv.fr"),
            create_admin(email="admin@herault.gouv.fr"),
        ]:
            with self.subTest(user_role=user.user_role):
                access, _ = proconnect_tokens(user)
                self.client.credentials(HTTP_AUTHORIZATION=f"JWT {access}")

                self.assertEqual(
                    self.client.get(SETTINGS_URL).status_code,
                    status.HTTP_403_FORBIDDEN,
                )
                self.assertEqual(self.put(True).status_code, status.HTTP_403_FORBIDDEN)

        self.assertFalse(ProConnectSettings.objects.exists())

    def test_super_admin_reads_the_default(self):
        self.as_super_admin()

        response = self.client.get(SETTINGS_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "requiredForAllUsers": False,
                "enabled": True,
                "configurationProblem": None,
                "superAdminEmailsCount": 2,
                "updatedAt": None,
            },
        )

    def test_super_admin_requires_it_for_all_then_not(self):
        self.as_super_admin()

        response = self.put(True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["required_for_all_users"])
        self.assertIsNotNone(response.data["updated_at"])
        self.assertTrue(
            self.client.get(reverse("proconnect")).data["required_for_all_users"]
        )

        response = self.put(False)

        self.assertFalse(response.data["required_for_all_users"])
        self.assertEqual(ProConnectSettings.objects.count(), 1)

    def test_change_is_logged_in_the_user_action_log(self):
        from core.models.user_action_log import UserActionLog

        self.as_super_admin()
        self.put(True)

        log = UserActionLog.objects.get()
        self.assertEqual(log.user, self.super_admin)
        self.assertIn("proconnect-settings", log.route)

    def test_cannot_be_required_while_not_configured(self):
        self.as_super_admin()

        # La configuration disparaît : le super-administrateur garde sa session ProConnect
        # le temps de la requête (requires_proconnect est faux, son jeton passe).
        with override_settings(PROCONNECT_CLIENT_SECRET=""):
            response = self.put(True)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("requiredForAllUsers", response.json())
            self.assertFalse(ProConnectSettings.objects.exists())

            get = self.client.get(SETTINGS_URL).json()
            self.assertFalse(get["enabled"])
            self.assertIn("client_secret", get["configurationProblem"])

            # Désactiver reste possible.
            self.assertEqual(self.put(False).status_code, status.HTTP_200_OK)

    def test_invalid_body_is_rejected(self):
        self.as_super_admin()

        response = self.client.put(SETTINGS_URL, {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(**PROCONNECT_SETTINGS)
class ProConnectForAllUsersCommandTests(BaseAPITestCase):
    def test_turns_it_on_and_off(self):
        call_command("proconnect_for_all_users", "on")
        self.assertTrue(ProConnectSettings.objects.get().required_for_all_users)

        call_command("proconnect_for_all_users", "off")
        self.assertFalse(ProConnectSettings.objects.get().required_for_all_users)

    def test_without_argument_changes_nothing(self):
        call_command("proconnect_for_all_users")

        self.assertFalse(ProConnectSettings.objects.exists())

    @override_settings(PROCONNECT_ISSUER="")
    def test_refuses_on_while_not_configured(self):
        with self.assertRaises(CommandError):
            call_command("proconnect_for_all_users", "on")

        call_command("proconnect_for_all_users", "off")
