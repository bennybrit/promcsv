"""Component tests: real HTTP servers, real Scraper, real filesystem — no fakes in the data path."""

from __future__ import annotations

import csv
import logging
import resource
import time

import pytest

from promcsv.runner import Runner, Watchdog
from promcsv.uploader import UploadError, Uploader

from conftest import corpus

COMPONENTS = ["mme", "gtp-broker", "sgw-cp", "sgw-up", "pgw-cp", "pgw-up"]


class RecordingUploader(Uploader):
    def __init__(self, exceptions=None):
        self.calls = []
        self.exceptions = list(exceptions or [])

    def upload(self, path, label):
        self.calls.append((label, path.name))
        if self.exceptions:
            exc = self.exceptions.pop(0)
            if exc is not None:
                raise exc

    def close(self):
        pass


def _expected_sample_count(text: str) -> int:
    return sum(
        1 for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    )


def _config(make_config, tmp_path, targets, **extra):
    return make_config(
        {
            "output_dir": str(tmp_path / "out"),
            "scrape_interval": "5m",
            "scrape_timeout": "5s",
            "targets": targets,
            **extra,
        }
    )


def _runner(cfg, uploader=None):
    r = Runner(cfg, uploader=uploader, watchdog=Watchdog(env={}))
    r.start()
    return r


def test_full_cycle_against_corpus_servers(make_config, tmp_path, local_metrics_server):
    targets = [
        {"label": name, "url": local_metrics_server(body=corpus(name))} for name in COMPONENTS
    ]
    cfg = _config(make_config, tmp_path, targets)
    up = RecordingUploader()
    r = _runner(cfg, uploader=up)
    try:
        stats = r.run_cycle()
    finally:
        r.close()

    assert stats.targets_ok == len(COMPONENTS)
    assert stats.written == len(COMPONENTS)
    assert stats.uploaded == len(COMPONENTS)
    uploaded = sorted(r.dirs.uploaded.glob("*.csv"))
    assert len(uploaded) == len(COMPONENTS)

    by_label = {p.name.rsplit("_", 1)[0]: p for p in uploaded}
    assert set(by_label) == set(COMPONENTS)

    for name in COMPONENTS:
        with open(by_label[name], newline="") as f:
            rows = list(csv.reader(f))
        assert rows[0] == ["timestamp", "metric", "type", "labels", "value"]
        assert len(rows) - 1 == _expected_sample_count(corpus(name))
        assert len({row[0] for row in rows[1:]}) == 1  # one identical timestamp per file

    # real-world type fidelity: mme declares process_cpu_seconds_total as gauge
    with open(by_label["mme"], newline="") as f:
        mme_rows = {row[1]: row for row in csv.reader(f)}
    assert mme_rows["process_cpu_seconds_total"][2] == "gauge"

    # histogram children carry the family type and their le label survives round-trip
    with open(by_label["gtp-broker"], newline="") as f:
        bucket_rows = [row for row in csv.reader(f) if row[1].endswith("_bucket")]
    assert bucket_rows
    assert all(row[2] == "histogram" for row in bucket_rows)
    assert any("le=" in row[3] for row in bucket_rows)


def test_one_server_500_one_garbage_others_fine(make_config, tmp_path, local_metrics_server, caplog):
    caplog.set_level(logging.INFO)
    targets = [
        {"label": "good", "url": local_metrics_server(body=corpus("mme"))},
        {"label": "broken", "url": local_metrics_server(body=b"oops", status=500)},
        {"label": "garbage", "url": local_metrics_server(body=b"this is {not prometheus\n\x00")},
    ]
    cfg = _config(make_config, tmp_path, targets)
    r = _runner(cfg, uploader=None)
    try:
        stats = r.run_cycle()
    finally:
        r.close()

    names = {p.name.rsplit("_", 1)[0] for p in r.dirs.ready.glob("*.csv")}
    assert names == {"good"}
    assert stats.targets_ok >= 1
    assert any("broken: scrape failed" in m and "500" in m for m in caplog.messages)
    assert any("garbage" in m and "malformed" in m for m in caplog.messages) or any(
        "garbage: 0 samples" in m for m in caplog.messages
    )


def test_upload_failure_then_success_across_cycles(make_config, tmp_path, local_metrics_server):
    targets = [{"label": "mme", "url": local_metrics_server(body=corpus("mme"))}]
    cfg = _config(make_config, tmp_path, targets)
    up = RecordingUploader(exceptions=[UploadError("s3 down", retryable=True)])
    r = _runner(cfg, uploader=up)
    try:
        stats1 = r.run_cycle()
        assert stats1.uploaded == 0
        assert len(list(r.dirs.ready.glob("*.csv"))) == 1

        stats2 = r.run_cycle()  # retries the old file first, then uploads the new one
        assert stats2.uploaded == 2
        assert len(list(r.dirs.ready.glob("*.csv"))) == 0
        assert len(list(r.dirs.uploaded.glob("*.csv"))) == 2
        # calls[0] is cycle 1's failed attempt; the successful pass is the last two calls
        assert up.calls[-2][1] < up.calls[-1][1]  # oldest-first (lexical = chronological)
    finally:
        r.close()


def test_slow_target_does_not_serialize_cycle(make_config, tmp_path, local_metrics_server):
    delay = 1.0
    targets = [
        {"label": f"slow{i}", "url": local_metrics_server(body=corpus("mme"), delay=delay)}
        for i in range(3)
    ] + [{"label": "fast", "url": local_metrics_server(body=corpus("mme"))}]
    cfg = _config(make_config, tmp_path, targets)
    r = _runner(cfg, uploader=None)
    try:
        start = time.monotonic()
        stats = r.run_cycle()
        elapsed = time.monotonic() - start
        session_count = len(r.scraper._sessions)  # close() clears the list
    finally:
        r.close()

    assert stats.targets_ok == 4
    # serialized would be >= 3 * delay; concurrent should be ~1 * delay
    assert elapsed < 2.5 * delay
    # concurrent scraping used one session per worker thread
    assert session_count >= 2


@pytest.mark.slow
def test_soak_memory_and_file_counts(make_config, tmp_path, local_metrics_server):
    targets = [{"label": "mme", "url": local_metrics_server(body=corpus("mme"))}]
    cfg = _config(make_config, tmp_path, targets, retention="7d")
    r = _runner(cfg, uploader=None)
    try:
        for _ in range(20):  # warmup: allocator high-water settles
            r.run_cycle()
        rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for _ in range(180):
            r.run_cycle()
        rss_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    finally:
        r.close()

    assert len(list(r.dirs.ready.glob("*.csv"))) == 200  # every cycle produced exactly one file
    assert (r.dirs.root / "status.json").exists()
    # ru_maxrss is KB on Linux; 200 cycles must not grow the peak by more than ~20 MB
    assert rss_after - rss_before < 20_000


# ------------------------------------------------------------ v1.1: gzip cycle


def test_gzip_full_cycle_against_corpus_servers(make_config, tmp_path, local_metrics_server):
    import gzip

    targets = [
        {"label": name, "url": local_metrics_server(body=corpus(name))} for name in COMPONENTS
    ]
    cfg = _config(make_config, tmp_path, targets, csv={"compress": "gzip"})
    up = RecordingUploader()
    r = _runner(cfg, uploader=up)
    try:
        stats = r.run_cycle()
    finally:
        r.close()

    assert stats.uploaded == len(COMPONENTS)
    uploaded = sorted(r.dirs.uploaded.iterdir())
    assert all(p.name.endswith(".csv.gz") for p in uploaded)
    by_label = {p.name.rsplit("_", 1)[0]: p for p in uploaded}
    for name in COMPONENTS:
        with gzip.open(by_label[name], "rt", encoding="utf-8", newline="") as fh:
            rows = list(csv.reader(fh))
        assert rows[0] == ["timestamp", "metric", "type", "labels", "value"]
        assert len(rows) - 1 == _expected_sample_count(corpus(name))


def test_flag_flip_mixed_lifecycle_drains(make_config, tmp_path, local_metrics_server):
    url = local_metrics_server(body=corpus("mme"))
    targets = [{"label": "mme", "url": url}]

    # Cycle 1: plain CSV, upload fails retryably -> file stays in ready/
    cfg_plain = _config(make_config, tmp_path, targets)
    up1 = RecordingUploader(exceptions=[UploadError("s3 down", retryable=True)])
    r1 = _runner(cfg_plain, uploader=up1)
    try:
        r1.run_cycle()
        assert len(list(r1.dirs.ready.glob("*.csv"))) == 1
    finally:
        r1.close()

    # Operator flips compress on; new runner, same output_dir
    cfg_gz = _config(make_config, tmp_path, targets, csv={"compress": "gzip"})
    up2 = RecordingUploader()
    r2 = _runner(cfg_gz, uploader=up2)
    try:
        stats = r2.run_cycle()
    finally:
        r2.close()

    assert stats.uploaded == 2  # the stranded .csv and the new .csv.gz
    assert len(list(r2.dirs.ready.iterdir())) == 0
    uploaded_names = sorted(p.name for p in r2.dirs.uploaded.iterdir())
    assert any(n.endswith(".csv") and not n.endswith(".csv.gz") for n in uploaded_names)
    assert any(n.endswith(".csv.gz") for n in uploaded_names)
