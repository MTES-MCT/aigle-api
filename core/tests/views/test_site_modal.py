from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.urls import reverse
from rest_framework import status

from core.models import UserActionLog, UserRole
from core.models.site_modal import SITE_MODAL_ID, SiteModal, SiteModalAudience
from core.services.site_modal import SiteModalService
from core.tests.base import BaseAPITestCase
from core.tests.fixtures.users import (
    add_user_to_group,
    create_admin,
    create_deactivated_user,
    create_regular_user,
    create_super_admin,
    create_user,
    create_user_group,
)

MODAL_BODY = {
    "title": "Découvrez le plan de contrôle",
    "body": "<p>Planifiez vos contrôles <strong>en quelques clics</strong>.</p>",
    "visible": True,
    "audience": "ALL",
    "expiresOn": None,
    "links": [
        {"label": "Créer mon plan", "url": "/control-plan"},
        {"label": "Voir le webinaire", "url": "https://example.com/webinaire"},
    ],
}


def create_modal(user_groups=None, **kwargs) -> SiteModal:
    modal = SiteModal.objects.create(
        **{
            "id": SITE_MODAL_ID,
            "title": "Nouveautés de décembre",
            "body": "<p>Le plan de contrôle est arrivé.</p>",
            "visible": True,
            "audience": SiteModalAudience.ALL,
            "links": [{"label": "En savoir plus", "url": "https://example.com"}],
            **kwargs,
        }
    )
    if user_groups:
        modal.user_groups.set(user_groups)
    return modal


class SiteModalViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("SiteModalView")
        self.super_admin = create_super_admin(email="modaladmin@test.com")
        self.admin = create_admin(email="modaladmin2@test.com")
        self.regular = create_regular_user(email="modaluser@test.com")
        self.group = create_user_group(name="DDTM 34 modale")
        self.other_group = create_user_group(name="Commune modale")

    def put_modal(self, body):
        return self.client.put(self.url, body, format="json")

    def test_unauthenticated(self):
        self.assertEqual(
            self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED
        )
        self.assertEqual(
            self.put_modal(MODAL_BODY).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_forbidden_below_super_admin(self):
        create_modal()

        for user in [self.regular, self.admin]:
            self.authenticate_user(user)
            self.assertEqual(
                self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN
            )
            self.assertEqual(
                self.put_modal({**MODAL_BODY, "title": "Piratée"}).status_code,
                status.HTTP_403_FORBIDDEN,
            )

        self.assertEqual(SiteModal.objects.get().title, "Nouveautés de décembre")

    def test_get_without_modal(self):
        self.authenticate_user(self.super_admin)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_get_hidden_modal(self):
        modal = create_modal(
            visible=False,
            audience=SiteModalAudience.USER_GROUPS,
            user_groups=[self.other_group, self.group],
            expires_on=date(2030, 1, 1),
        )
        self.authenticate_user(self.super_admin)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["uuid"], str(modal.uuid))
        self.assertFalse(data["visible"])
        self.assertEqual(data["audience"], "USER_GROUPS")
        self.assertEqual(
            data["userGroups"],
            [
                {"uuid": str(self.other_group.uuid), "name": "Commune modale"},
                {"uuid": str(self.group.uuid), "name": "DDTM 34 modale"},
            ],
        )
        self.assertEqual(data["expiresOn"], "2030-01-01")
        self.assertFalse(data["expired"])
        self.assertNotIn("revision", data)

    def test_get_expired(self):
        create_modal(expires_on=SiteModalService.today())
        self.authenticate_user(self.super_admin)
        self.assertTrue(self.client.get(self.url).json()["expired"])

    def test_put_creates_then_replaces_the_modal(self):
        self.authenticate_user(self.super_admin)

        response = self.put_modal(
            {
                **MODAL_BODY,
                "audience": "USER_GROUPS",
                "userGroupUuids": [str(self.group.uuid)],
                "expiresOn": "2030-01-01",
            }
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["title"], MODAL_BODY["title"])
        self.assertEqual(data["links"], MODAL_BODY["links"])
        self.assertEqual(
            data["userGroups"],
            [{"uuid": str(self.group.uuid), "name": "DDTM 34 modale"}],
        )
        self.assertEqual(data["expiresOn"], "2030-01-01")

        response = self.put_modal(
            {
                "title": "Nouvelle version",
                "visible": False,
                "audience": "ALL",
                "userGroupUuids": [str(self.group.uuid)],
            }
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(SiteModal.objects.count(), 1)
        modal = SiteModal.objects.get()
        self.assertEqual(modal.id, SITE_MODAL_ID)
        self.assertEqual(str(modal.uuid), data["uuid"])
        self.assertEqual(modal.title, "Nouvelle version")
        self.assertFalse(modal.visible)
        self.assertEqual(modal.audience, SiteModalAudience.ALL)
        # a PUT replaces the whole modal, and the groups only go with USER_GROUPS
        self.assertEqual(modal.body, "")
        self.assertEqual(modal.links, [])
        self.assertIsNone(modal.expires_on)
        self.assertFalse(modal.user_groups.exists())

    def test_put_show_again(self):
        self.authenticate_user(self.super_admin)
        self.put_modal(MODAL_BODY)
        revision = SiteModal.objects.get().revision

        self.put_modal({**MODAL_BODY, "title": "Coquille corrigée"})
        self.assertEqual(SiteModal.objects.get().revision, revision)

        self.put_modal({**MODAL_BODY, "showAgain": True})
        self.assertNotEqual(SiteModal.objects.get().revision, revision)

    def test_put_sanitizes_the_body(self):
        self.authenticate_user(self.super_admin)
        response = self.put_modal(
            {
                **MODAL_BODY,
                "body": '<p onclick="x()">Texte<script>alert(1)</script> <a href="javascript:alert(1)">lien</a></p>',
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = SiteModal.objects.get().body
        self.assertNotIn("script", body)
        self.assertNotIn("onclick", body)
        self.assertNotIn("javascript", body)
        self.assertIn("<p>Texte", body)

    def test_put_invalid(self):
        self.authenticate_user(self.super_admin)
        deleted_group = create_user_group(name="Groupe supprimé")
        deleted_group.deleted = True
        deleted_group.save()

        def without(key):
            return {k: v for k, v in MODAL_BODY.items() if k != key}

        def with_link(url):
            return {**MODAL_BODY, "links": [{"label": "Lien", "url": url}]}

        cases = [
            ({**MODAL_BODY, "title": ""}, "title"),
            (without("title"), "title"),
            (without("visible"), "visible"),
            (without("audience"), "audience"),
            ({**MODAL_BODY, "audience": "ADMINS"}, "audience"),
            ({**MODAL_BODY, "audience": "USER_GROUPS"}, "userGroupUuids"),
            (
                {**MODAL_BODY, "audience": "USER_GROUPS", "userGroupUuids": []},
                "userGroupUuids",
            ),
            (
                {
                    **MODAL_BODY,
                    "audience": "USER_GROUPS",
                    "userGroupUuids": [str(deleted_group.uuid)],
                },
                "userGroupUuids",
            ),
            ({**MODAL_BODY, "expiresOn": "01/01/2030"}, "expiresOn"),
            (with_link("pas un lien"), "links"),
            (with_link("javascript:alert(1)"), "links"),
            (with_link("ftp://example.com/f"), "links"),
            (with_link("//evil.example.com"), "links"),
            (with_link("https://"), "links"),
            (
                {**MODAL_BODY, "links": [{"label": "", "url": "https://example.com"}]},
                "links",
            ),
            (
                {
                    **MODAL_BODY,
                    "links": [
                        {"label": f"Lien {index}", "url": "https://example.com"}
                        for index in range(4)
                    ],
                },
                "links",
            ),
        ]

        for body, field in cases:
            with self.subTest(field=field, body=body):
                response = self.put_modal(body)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.json())

        self.assertFalse(SiteModal.objects.exists())

    def test_put_is_logged(self):
        self.authenticate_user(self.super_admin)
        self.put_modal(MODAL_BODY)

        log = UserActionLog.objects.get(user=self.super_admin)
        self.assertEqual(log.route, self.url)


class SiteModalCurrentViewTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("SiteModalCurrentView")
        self.group = create_user_group(name="DDTM 34 modale")
        self.member = create_regular_user(email="modalmember@test.com")
        add_user_to_group(self.member, self.group)
        self.outsider = create_regular_user(email="modaloutsider@test.com")
        add_user_to_group(self.outsider, create_user_group(name="Autre groupe"))

    def get_as(self, user):
        self.authenticate_user(user)
        return self.client.get(self.url)

    def test_unauthenticated(self):
        create_modal()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivated(self):
        create_modal()
        self.assertEqual(
            self.get_as(
                create_deactivated_user(email="modaldeac@test.com")
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.get_as(
                create_user(email="modaldeac2@test.com", user_role=UserRole.DEACTIVATED)
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_without_modal(self):
        response = self.get_as(self.member)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_shown_to_everyone(self):
        modal = create_modal()

        for user in [
            self.member,
            self.outsider,
            create_super_admin("modalsa@test.com"),
        ]:
            response = self.get_as(user)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                response.json(),
                {
                    "revision": str(modal.revision),
                    "title": "Nouveautés de décembre",
                    "body": "<p>Le plan de contrôle est arrivé.</p>",
                    "links": [
                        {"label": "En savoir plus", "url": "https://example.com"}
                    ],
                },
            )

    def test_hidden(self):
        create_modal(visible=False)
        response = self.get_as(self.member)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_to_user_groups(self):
        create_modal(audience=SiteModalAudience.USER_GROUPS, user_groups=[self.group])

        self.assertEqual(self.get_as(self.member).status_code, status.HTTP_200_OK)
        for user in [self.outsider, create_super_admin("modalsa@test.com")]:
            self.assertEqual(self.get_as(user).status_code, status.HTTP_204_NO_CONTENT)

    def test_to_a_deleted_group(self):
        create_modal(audience=SiteModalAudience.USER_GROUPS, user_groups=[self.group])
        self.group.deleted = True
        self.group.save()

        self.assertEqual(
            self.get_as(self.member).status_code, status.HTTP_204_NO_CONTENT
        )

    def test_expiry_is_a_paris_date(self):
        create_modal(expires_on=date(2026, 12, 20))
        paris = ZoneInfo("Europe/Paris")

        for now, shown in [
            (datetime(2026, 12, 19, 23, 59, tzinfo=paris), True),
            # 23:30 UTC on the 19th is already the 20th in Paris
            (datetime(2026, 12, 19, 23, 30, tzinfo=ZoneInfo("UTC")), False),
            (datetime(2026, 12, 20, 0, 0, tzinfo=paris), False),
            (datetime(2026, 12, 25, 12, 0, tzinfo=paris), False),
        ]:
            with self.subTest(now=now), patch(
                "django.utils.timezone.now", return_value=now
            ):
                self.assertEqual(
                    self.get_as(self.member).status_code,
                    status.HTTP_200_OK if shown else status.HTTP_204_NO_CONTENT,
                )

    def test_future_expiry(self):
        create_modal(expires_on=SiteModalService.today() + timedelta(days=1))
        self.assertEqual(self.get_as(self.member).status_code, status.HTTP_200_OK)

    def test_read_only(self):
        self.authenticate_user(create_super_admin("modalsa@test.com"))
        response = self.client.put(self.url, MODAL_BODY, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
