from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from core.middlewares.logs import RequestLoggingMiddleware


class RequestLoggingMiddlewareTests(SimpleTestCase):
    def test_control_characters_of_the_path_are_escaped(self):
        middleware = RequestLoggingMiddleware(lambda request: HttpResponse())
        request = RequestFactory().get("/api/x%0AINFO forged line%1b[31m/")

        with self.assertLogs("aigle", level="INFO") as logs:
            middleware(request)

        message = logs.records[0].getMessage()
        self.assertNotIn("\n", message)
        self.assertNotIn("\x1b", message)
        self.assertIn("\\nINFO forged line\\x1b[31m", message)
        self.assertIn("\\n", logs.records[0].endpoint)
