from django.urls import reverse
from rest_framework import status

from core.models import UserActionLog, UserRole
from core.models.site_banner import (
    SITE_BANNER_ID,
    SiteBanner,
    SiteBannerPlacement,
    SiteBannerType,
)
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.users import (
    create_admin,
    create_deactivated_user,
    create_regular_user,
    create_super_admin,
    create_user,
)

BANNER_BODY = {
    "title": "Passez à ProConnect avant le 3 décembre",
    "body": "<p>En tant qu’administrateur, vous devez <strong>dès à présent</strong> vous connecter via ProConnect.</p>",
    "bannerType": "WARNING",
    "visible": True,
    "placement": "APP_AND_LOGIN",
    "links": [
        {"label": "Passer à ProConnect", "url": "https://www.proconnect.gouv.fr/"},
        {
            "label": "Activer la double authentification",
            "url": "https://example.com/2fa",
        },
    ],
}


def create_banner(**kwargs) -> SiteBanner:
    return SiteBanner.objects.create(
        **{
            "id": SITE_BANNER_ID,
            "title": "Maintenance jeudi",
            "body": "<p>AIGLE sera indisponible de 12h à 14h.</p>",
            "banner_type": SiteBannerType.INFO,
            "visible": True,
            "placement": SiteBannerPlacement.APP,
            "links": [{"label": "En savoir plus", "url": "https://example.com"}],
            **kwargs,
        }
    )


class SiteBannerViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("SiteBannerView")
        self.super_admin = create_super_admin(email="banneradmin@test.com")
        self.admin = create_admin(email="banneradmin2@test.com")
        self.regular = create_regular_user(email="banneruser@test.com")

    def put_banner(self, body):
        return self.client.put(self.url, body, format="json")

    def test_get_unauthenticated(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_get_deactivated(self):
        create_banner()

        self.authenticate_user(create_deactivated_user(email="bannerdeac@test.com"))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        self.authenticate_user(
            create_user(email="bannerdeac2@test.com", user_role=UserRole.DEACTIVATED)
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_without_banner(self):
        self.authenticate_user(self.regular)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_get_visible_banner(self):
        banner = create_banner()
        self.authenticate_user(self.regular)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["uuid"], str(banner.uuid))
        self.assertEqual(data["title"], "Maintenance jeudi")
        self.assertEqual(data["bannerType"], "INFO")
        self.assertTrue(data["visible"])
        self.assertEqual(data["placement"], "APP")
        self.assertEqual(
            data["links"], [{"label": "En savoir plus", "url": "https://example.com"}]
        )

    def test_get_by_placement(self):
        banner = create_banner()

        for placement, shown in [
            (SiteBannerPlacement.APP, True),
            (SiteBannerPlacement.APP_AND_LOGIN, True),
            (SiteBannerPlacement.LOGIN, False),
        ]:
            with self.subTest(placement=placement):
                banner.placement = placement
                banner.save()

                self.authenticate_user(self.regular)
                response = self.client.get(self.url)
                self.assertEqual(
                    response.status_code,
                    status.HTTP_200_OK if shown else status.HTTP_204_NO_CONTENT,
                )

                # the super admins edit it wherever it is shown
                self.authenticate_user(self.super_admin)
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()["placement"], placement)

    def test_get_hidden_banner(self):
        create_banner(visible=False)

        for user in [self.regular, self.admin]:
            self.authenticate_user(user)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # the super admins still edit it
        self.authenticate_user(self.super_admin)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["title"], "Maintenance jeudi")
        self.assertFalse(response.json()["visible"])

    def test_put_forbidden_below_super_admin(self):
        for user in [self.regular, self.admin]:
            self.authenticate_user(user)
            response = self.put_banner(BANNER_BODY)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.assertFalse(SiteBanner.objects.exists())

    def test_put_unauthenticated(self):
        response = self.put_banner(BANNER_BODY)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_put_creates_then_replaces_the_banner(self):
        self.authenticate_user(self.super_admin)

        response = self.put_banner(BANNER_BODY)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["title"], BANNER_BODY["title"])
        self.assertEqual(data["bannerType"], "WARNING")
        self.assertEqual(data["placement"], "APP_AND_LOGIN")
        self.assertEqual(data["links"], BANNER_BODY["links"])
        first_updated_at = data["updatedAt"]

        response = self.put_banner(
            {
                "title": "Nouvelle version",
                "bannerType": "ALERT",
                "visible": False,
                "placement": "LOGIN",
            }
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(SiteBanner.objects.count(), 1)
        banner = SiteBanner.objects.get()
        self.assertEqual(banner.id, SITE_BANNER_ID)
        self.assertEqual(str(banner.uuid), data["uuid"])
        self.assertEqual(banner.title, "Nouvelle version")
        self.assertEqual(banner.banner_type, SiteBannerType.ALERT)
        self.assertFalse(banner.visible)
        self.assertEqual(banner.placement, SiteBannerPlacement.LOGIN)
        # a PUT replaces the whole banner
        self.assertEqual(banner.body, "")
        self.assertEqual(banner.links, [])
        self.assertNotEqual(response.json()["updatedAt"], first_updated_at)

    def test_put_sanitizes_the_body(self):
        self.authenticate_user(self.super_admin)
        response = self.put_banner(
            {
                **BANNER_BODY,
                "body": '<p onclick="x()">Texte<script>alert(1)</script> <a href="javascript:alert(1)">lien</a></p><h1>Titre</h1>',
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = SiteBanner.objects.get().body
        self.assertNotIn("script", body)
        self.assertNotIn("onclick", body)
        self.assertNotIn("javascript", body)
        self.assertNotIn("<h1>", body)
        self.assertIn("<p>Texte", body)

    def test_put_empty_body(self):
        self.authenticate_user(self.super_admin)
        response = self.put_banner({**BANNER_BODY, "body": "<p></p>"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(SiteBanner.objects.get().body, "")

    def test_put_invalid(self):
        self.authenticate_user(self.super_admin)
        cases = [
            ({**BANNER_BODY, "title": ""}, "title"),
            (
                {key: value for key, value in BANNER_BODY.items() if key != "title"},
                "title",
            ),
            ({**BANNER_BODY, "bannerType": "SUCCESS"}, "bannerType"),
            ({**BANNER_BODY, "placement": "EVERYWHERE"}, "placement"),
            (
                {
                    key: value
                    for key, value in BANNER_BODY.items()
                    if key != "placement"
                },
                "placement",
            ),
            (
                {key: value for key, value in BANNER_BODY.items() if key != "visible"},
                "visible",
            ),
            (
                {**BANNER_BODY, "links": [{"label": "", "url": "https://example.com"}]},
                "links",
            ),
            (
                {**BANNER_BODY, "links": [{"label": "Lien", "url": "pas un lien"}]},
                "links",
            ),
            (
                {
                    **BANNER_BODY,
                    "links": [{"label": "Lien", "url": "javascript:alert(1)"}],
                },
                "links",
            ),
            (
                {
                    **BANNER_BODY,
                    "links": [{"label": "Lien", "url": "ftp://example.com/f"}],
                },
                "links",
            ),
            (
                {
                    **BANNER_BODY,
                    "links": [
                        {"label": f"Lien {index}", "url": "https://example.com"}
                        for index in range(5)
                    ],
                },
                "links",
            ),
        ]

        for body, field in cases:
            with self.subTest(field=field, body=body):
                response = self.put_banner(body)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.json())

        self.assertFalse(SiteBanner.objects.exists())

    def test_put_drops_unknown_link_keys(self):
        self.authenticate_user(self.super_admin)
        response = self.put_banner(
            {
                **BANNER_BODY,
                "links": [
                    {"label": "Lien", "url": "https://example.com", "target": "_self"}
                ],
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            SiteBanner.objects.get().links,
            [{"label": "Lien", "url": "https://example.com"}],
        )

    def test_put_is_logged(self):
        self.authenticate_user(self.super_admin)
        self.put_banner(BANNER_BODY)

        log = UserActionLog.objects.get(user=self.super_admin)
        self.assertEqual(log.route, self.url)


class SiteBannerLoginViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("SiteBannerLoginView")

    def test_without_banner(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_by_placement(self):
        banner = create_banner()

        for placement, shown in [
            (SiteBannerPlacement.APP, False),
            (SiteBannerPlacement.LOGIN, True),
            (SiteBannerPlacement.APP_AND_LOGIN, True),
        ]:
            with self.subTest(placement=placement):
                banner.placement = placement
                banner.save()
                response = self.client.get(self.url)
                self.assertEqual(
                    response.status_code,
                    status.HTTP_200_OK if shown else status.HTTP_204_NO_CONTENT,
                )

    def test_hidden_banner(self):
        create_banner(placement=SiteBannerPlacement.LOGIN, visible=False)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_only_what_is_shown(self):
        create_banner(placement=SiteBannerPlacement.LOGIN)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "title": "Maintenance jeudi",
                "body": "<p>AIGLE sera indisponible de 12h à 14h.</p>",
                "bannerType": "INFO",
                "links": [{"label": "En savoir plus", "url": "https://example.com"}],
            },
        )

    def test_stale_token_ignored(self):
        create_banner(placement=SiteBannerPlacement.LOGIN)
        self.client.credentials(HTTP_AUTHORIZATION="JWT not-a-token")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_read_only(self):
        response = self.client.put(self.url, BANNER_BODY, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertFalse(SiteBanner.objects.exists())
