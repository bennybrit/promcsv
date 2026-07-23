"""Scraper tests: HTTP handling, size/deadline limits, per-thread sessions."""

from __future__ import annotations

import threading
import time

import pytest
import requests

from conftest import FakeResponse, FakeSession
from promcsv import __version__
from promcsv.config import Target
from promcsv.scraper import ScrapeError, Scraper

TARGET = Target(label="t1", url="http://example.invalid/metrics")


def make_scraper(fake: FakeSession, **kwargs) -> Scraper:
    kwargs.setdefault("timeout", 5.0)
    return Scraper(session_factory=lambda: fake, **kwargs)


def test_fetch_returns_exact_body_text():
    fake = FakeSession(response=FakeResponse(body=b"metric_a 1\nmetric_b 2\n"))
    scraper = make_scraper(fake)
    assert scraper.fetch(TARGET) == "metric_a 1\nmetric_b 2\n"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["url"] == TARGET.url
    assert call["stream"] is True
    assert call["timeout"] == 5.0


def test_default_session_has_headers():
    scraper = Scraper(timeout=1.0)
    try:
        session = scraper._session()
        assert session.headers["Accept"] == "text/plain"
        assert session.headers["User-Agent"] == f"promcsv/{__version__}"
    finally:
        scraper.close()


def test_fetch_from_real_server(local_metrics_server):
    url = local_metrics_server(body=b"up 1\n")
    scraper = Scraper(timeout=5.0)
    try:
        assert scraper.fetch(Target(label="real", url=url)) == "up 1\n"
    finally:
        scraper.close()


@pytest.mark.parametrize("status", [404, 500])
def test_non_200_raises_with_status(status):
    fake = FakeSession(response=FakeResponse(status_code=status, body=b"nope"))
    scraper = make_scraper(fake)
    with pytest.raises(ScrapeError) as e:
        scraper.fetch(TARGET)
    assert str(status) in str(e.value)


@pytest.mark.parametrize(
    "exc", [requests.ConnectionError("connection refused"), requests.Timeout("read timed out")]
)
def test_requests_exceptions_wrapped(exc):
    fake = FakeSession(exc=exc)
    scraper = make_scraper(fake)
    with pytest.raises(ScrapeError) as e:
        scraper.fetch(TARGET)
    assert str(exc) in str(e.value)


def test_body_too_large():
    fake = FakeSession(response=FakeResponse(body=b"x" * 500, chunk_size=64))
    scraper = make_scraper(fake, max_body_bytes=100)
    with pytest.raises(ScrapeError) as e:
        scraper.fetch(TARGET)
    assert "large" in str(e.value).lower()


def test_encoding_none_falls_back_to_utf8():
    text = "métrique{pays=\"île\"} 1\n"
    fake = FakeSession(response=FakeResponse(body=text.encode("utf-8"), encoding=None))
    scraper = make_scraper(fake)
    assert scraper.fetch(TARGET) == text


def test_same_thread_reuses_session():
    factory_calls = 0

    def factory():
        nonlocal factory_calls
        factory_calls += 1
        return FakeSession(response=FakeResponse(body=b"a 1\n"))

    scraper = Scraper(timeout=5.0, session_factory=factory)
    assert scraper.fetch(TARGET) == "a 1\n"
    assert scraper.fetch(TARGET) == "a 1\n"
    assert factory_calls == 1


def test_per_thread_sessions():
    created: list[FakeSession] = []

    def factory():
        fake = FakeSession(response=FakeResponse(body=b"a 1\n"))
        created.append(fake)
        return fake

    scraper = Scraper(timeout=5.0, session_factory=factory)
    scraper.fetch(TARGET)
    results: list[str] = []
    thread = threading.Thread(target=lambda: results.append(scraper.fetch(TARGET)))
    thread.start()
    thread.join()
    assert results == ["a 1\n"]
    assert len(created) == 2


class _DripResponse(FakeResponse):
    """Yields the body one byte at a time with a delay between chunks."""

    def iter_content(self, chunk_size=65536):
        for chunk in super().iter_content(1):
            time.sleep(0.05)
            yield chunk


def test_slow_drip_body_hits_overall_deadline():
    fake = FakeSession(response=_DripResponse(body=b"x" * 50))
    scraper = make_scraper(fake, timeout=0.15)
    with pytest.raises(ScrapeError) as e:
        scraper.fetch(TARGET)
    assert "timed out" in str(e.value)


class _BrokenResponse(FakeResponse):
    """Raises a requests error mid-body."""

    def iter_content(self, chunk_size=65536):
        yield b"partial"
        raise requests.exceptions.ChunkedEncodingError("connection broken mid-body")


def test_mid_body_requests_error_wrapped():
    fake = FakeSession(response=_BrokenResponse())
    scraper = make_scraper(fake)
    with pytest.raises(ScrapeError) as e:
        scraper.fetch(TARGET)
    assert "connection broken mid-body" in str(e.value)


def test_slow_server_times_out_within_bound(local_metrics_server):
    url = local_metrics_server(body=b"m 1\n", delay=1.0)
    scraper = Scraper(timeout=0.3)
    start = time.monotonic()
    try:
        with pytest.raises(ScrapeError):
            scraper.fetch(Target(label="slow", url=url))
    finally:
        scraper.close()
    assert time.monotonic() - start < 3.0


def test_close_closes_sessions_from_all_threads():
    class ClosableFakeSession(FakeSession):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.closed = False

        def close(self):
            self.closed = True

    created: list[ClosableFakeSession] = []

    def factory():
        fake = ClosableFakeSession(response=FakeResponse(body=b"a 1\n"))
        created.append(fake)
        return fake

    scraper = Scraper(timeout=5.0, session_factory=factory)
    scraper.fetch(TARGET)
    thread = threading.Thread(target=lambda: scraper.fetch(TARGET))
    thread.start()
    thread.join()
    assert len(created) == 2
    scraper.close()
    assert all(session.closed for session in created)
