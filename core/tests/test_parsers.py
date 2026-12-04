from django.urls import reverse
from rest_framework import status

from core.tests.base import BaseAPITestCase
from core.tests.fixtures.users import create_api_key, create_regular_user

PATH_VALIDATION_URL = "/api/help-center/path-validation/"


class CamelCaseParsersTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate_user(create_regular_user())

    def test_json_keys_are_snake_cased(self):
        response = self.client.patch(
            PATH_VALIDATION_URL, {"check": [0], "itemCount": 5}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["itemCount"], 5)

    def test_non_text_charset_is_rejected(self):
        response = self.client.generic(
            "PATCH",
            PATH_VALIDATION_URL,
            b'{"check": [0]}',
            content_type="application/json; charset=bz2_codec",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("charset", response.json()["detail"])

    def test_malformed_json_is_rejected(self):
        response = self.client.generic(
            "PATCH",
            PATH_VALIDATION_URL,
            b'{"check": [0',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("JSON parse error", response.json()["detail"])


class CamelCaseFormParsersTests(BaseAPITestCase):
    """The external test view echoes request.data: form and multipart bodies are
    snake_cased like JSON ones."""

    def setUp(self):
        super().setUp()
        _, key = create_api_key(name="Parsers")
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def test_multipart_keys_are_snake_cased(self):
        response = self.client.post(
            reverse("ExternalAPITestView"), {"fieldOne": "a"}, format="multipart"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["received_data"]["field_one"], "a")

    def test_form_keys_are_snake_cased(self):
        response = self.client.post(
            reverse("ExternalAPITestView"),
            "fieldOne=a",
            content_type="application/x-www-form-urlencoded",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["received_data"]["field_one"], "a")
