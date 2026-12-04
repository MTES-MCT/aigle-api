import logging
import os
import queue
import sys
import threading
import time
from typing import List, Optional, Tuple

import requests

_STOP = object()

BasicAuth = Optional[Tuple[str, str]]


class _TimeoutSession(requests.Session):
    def __init__(self, timeout: float):
        super().__init__()
        self.timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        return super().request(*args, **kwargs)


class _Emitter:
    """Loki push API (v1) client.

    The labels are the ones python-logging-loki used to send (`severity`, `logger`),
    so the Cockpit queries and dashboards keep working.
    """

    success_response_code = 204

    def __init__(self, url: str, tags: Optional[dict], auth: BasicAuth, timeout: float):
        self.url = url
        self.tags = dict(tags or {})
        self.auth = auth
        self.timeout = timeout
        self._session: Optional[requests.Session] = None

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self._session = _TimeoutSession(self.timeout)
            self._session.auth = self.auth or None
        return self._session

    def close(self):
        if self._session is not None:
            self._session.close()
            self._session = None

    def build_stream(self, record: logging.LogRecord, line: str) -> dict:
        labels = {
            **self.tags,
            "severity": record.levelname.lower(),
            "logger": record.name,
        }
        # record.created, not the send time: records leave the queue later
        return {
            "stream": labels,
            "values": [[str(int(record.created * 1e9)), line]],
        }


class BackgroundLokiHandler(logging.Handler):
    """Pushes records to Loki from a background thread, in batches, with a timeout.

    python-logging-loki's LokiHandler posted inside the caller with no timeout: during the
    Cockpit outage of 2026-11-24 every API request hung until gunicorn killed the
    worker. Here a request only enqueues; when Loki fails, records are dropped for
    `retry_after_seconds` instead of piling up.
    """

    def __init__(
        self,
        url: str,
        tags: Optional[dict] = None,
        auth: BasicAuth = None,
        timeout: float = 5,
        max_queue_size: int = 10_000,
        batch_size: int = 200,
        retry_after_seconds: float = 60,
    ):
        super().__init__()
        self.emitter = _Emitter(url, tags, auth, timeout)
        self.timeout = timeout
        self.max_queue_size = max_queue_size
        self.batch_size = batch_size
        self.retry_after_seconds = retry_after_seconds
        self._pid: Optional[int] = None
        self._queue: Optional[queue.Queue] = None
        self._thread: Optional[threading.Thread] = None
        self._paused_until = 0.0
        self._dropped = 0

    def emit(self, record: logging.LogRecord):
        try:
            # started lazily per process: gunicorn and celery fork after settings load,
            # and a thread does not survive a fork
            if self._pid != os.getpid():
                self._start()
            self._queue.put_nowait((record, self.format(record)))
        except queue.Full:
            self._dropped += 1
        except Exception:
            self.handleError(record)

    def _start(self):
        self._pid = os.getpid()
        self._queue = queue.Queue(maxsize=self.max_queue_size)
        # drop, don't close, a session inherited from the parent: its sockets are shared
        self.emitter._session = None
        self._paused_until = 0.0
        self._dropped = 0
        self._thread = threading.Thread(
            target=self._run, args=(self._queue,), name="loki-push", daemon=True
        )
        self._thread.start()

    def _run(self, records: queue.Queue):
        while True:
            item = records.get()
            if item is _STOP:
                return
            batch = [item]
            stop = False
            while len(batch) < self.batch_size:
                try:
                    item = records.get_nowait()
                except queue.Empty:
                    break
                if item is _STOP:
                    stop = True
                    break
                batch.append(item)
            self._push(batch)
            if stop:
                return

    def _push(self, batch: List[Tuple[logging.LogRecord, str]]):
        if time.monotonic() < self._paused_until:
            self._dropped += len(batch)
            return
        try:
            payload = {
                "streams": [
                    self.emitter.build_stream(record, line) for record, line in batch
                ]
            }
            response = self.emitter.session.post(self.emitter.url, json=payload)
            if response.status_code != self.emitter.success_response_code:
                raise ValueError(f"Loki answered {response.status_code}")
        except Exception as error:
            self.emitter.close()
            self._paused_until = time.monotonic() + self.retry_after_seconds
            self._dropped += len(batch)
            # stderr, not logging: logging here would feed this handler again
            sys.stderr.write(
                f"Loki push failed ({error!r}), {self._dropped} records dropped so far, "
                f"retrying in {self.retry_after_seconds}s\n"
            )

    def close(self):
        if self._thread is not None and self._pid == os.getpid():
            try:
                self._queue.put_nowait(_STOP)
                self._thread.join(self.timeout)
            except queue.Full:
                pass
        super().close()
