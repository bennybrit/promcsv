"""Fetch Prometheus metrics bodies over HTTP.

Sessions are created per-thread (requests.Session thread-safety is not
guaranteed) and every created session is tracked so close() can shut
them all down.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import requests

from promcsv import __version__
from promcsv.config import Target

_CHUNK_SIZE = 65536


class ScrapeError(Exception):
    """A scrape failed: HTTP error, network failure, timeout, or oversized body."""


def _default_session_factory() -> requests.Session:
    session = requests.Session()
    session.headers.update({"Accept": "text/plain", "User-Agent": f"promcsv/{__version__}"})
    return session


class Scraper:
    """Fetches metrics text from targets with body-size and overall-deadline limits."""

    def __init__(
        self,
        timeout: float,
        max_body_bytes: int = 64 * 2**20,
        session_factory: Callable[[], requests.Session] | None = None,
    ):
        self.timeout = timeout
        self.max_body_bytes = max_body_bytes
        self._session_factory = session_factory or _default_session_factory
        self._local = threading.local()
        self._lock = threading.Lock()
        self._sessions: list = []

    def _session(self):
        """Return this thread's session, creating (and remembering) it on first use."""
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._session_factory()
            self._local.session = session
            with self._lock:
                self._sessions.append(session)
        return session

    def fetch(self, target: Target) -> str:
        """GET target.url and return the decoded body; raises ScrapeError on failure.

        Enforces max_body_bytes and an overall monotonic deadline of self.timeout
        checked per chunk (requests' read timeout is only between-bytes, so a
        slow-drip body would otherwise never time out).
        """
        deadline = time.monotonic() + self.timeout
        session = self._session()
        response = None
        try:
            response = session.get(target.url, stream=True, timeout=self.timeout)
            if response.status_code != 200:
                raise ScrapeError(f"scrape of {target.url} failed: HTTP {response.status_code}")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                total += len(chunk)
                if total > self.max_body_bytes:
                    raise ScrapeError(
                        f"scrape of {target.url} failed: body too large "
                        f"(exceeds {self.max_body_bytes} bytes)"
                    )
                if time.monotonic() > deadline:
                    raise ScrapeError(f"scrape of {target.url} timed out after {self.timeout:g}s")
                chunks.append(chunk)
            encoding = response.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")
        except requests.RequestException as e:
            raise ScrapeError(f"scrape of {target.url} failed: {e}") from e
        finally:
            if response is not None:
                response.close()

    def close(self) -> None:
        """Close every session created by any thread."""
        with self._lock:
            sessions = self._sessions
            self._sessions = []
        for session in sessions:
            session.close()
