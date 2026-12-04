import http.server
import json
import logging
import socket
import threading
import time
from unittest import TestCase

from core.utils.loki import BackgroundLokiHandler


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def _start_server(handle_post):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            handle_post(self, json.loads(body))

        def log_message(self, *args):
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/loki/api/v1/push"


def _record(message="API call"):
    return logging.LogRecord("aigle", logging.INFO, __file__, 1, message, None, None)


def _wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class BackgroundLokiHandlerTests(TestCase):
    def test_pushes_records_with_tags(self):
        received = []

        def handle_post(request, payload):
            received.extend(payload["streams"])
            request.send_response(204)
            request.end_headers()

        server, url = _start_server(handle_post)
        self.addCleanup(server.shutdown)
        handler = BackgroundLokiHandler(url=url, tags={"job": "django_api"})
        self.addCleanup(handler.close)

        record = _record()
        handler.handle(record)

        self.assertTrue(_wait_for(lambda: received))
        self.assertEqual(received[0]["stream"]["job"], "django_api")
        self.assertEqual(received[0]["stream"]["severity"], "info")
        self.assertEqual(received[0]["stream"]["logger"], "aigle")
        self.assertEqual(
            received[0]["values"][0], [str(int(record.created * 1e9)), "API call"]
        )

    def test_hanging_loki_does_not_block_the_caller(self):
        # accepts the connection but never answers, like Cockpit on 2026-11-24
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/loki/api/v1/push"
        handler = BackgroundLokiHandler(url=url, timeout=0.5, retry_after_seconds=60)
        self.addCleanup(handler.close)

        start = time.monotonic()
        for _ in range(50):
            handler.handle(_record())
        self.assertLess(time.monotonic() - start, 0.2)

        # the push times out, then records are dropped until retry_after_seconds
        self.assertTrue(_wait_for(lambda: handler._paused_until > 0))
        handler.handle(_record())
        self.assertTrue(_wait_for(lambda: handler._queue.empty()))

    def test_full_queue_drops_records(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/loki/api/v1/push"
        handler = BackgroundLokiHandler(
            url=url, timeout=2, max_queue_size=5, batch_size=1
        )
        self.addCleanup(handler.close)

        for _ in range(20):
            handler.handle(_record())

        self.assertGreater(handler._dropped, 0)
        self.assertLessEqual(handler._queue.qsize(), 5)

    def test_error_response_pauses_pushes(self):
        calls = []

        def handle_post(request, payload):
            calls.append(payload)
            request.send_response(500)
            request.end_headers()

        server, url = _start_server(handle_post)
        self.addCleanup(server.shutdown)
        handler = BackgroundLokiHandler(url=url, retry_after_seconds=60)
        self.addCleanup(handler.close)

        handler.handle(_record())
        self.assertTrue(_wait_for(lambda: handler._paused_until > 0))
        handler.handle(_record())
        self.assertTrue(_wait_for(lambda: handler._queue.empty()))
        time.sleep(0.1)

        self.assertEqual(len(calls), 1)
