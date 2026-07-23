"""Runner tests: scheduling math, cycle orchestration, upload pass, watchdog, straggler valve."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from datetime import datetime, timezone

import pytest

from promcsv import runner as runner_mod
from promcsv.config import Target
from promcsv.runner import (
    ALIGN_SKEW_THRESHOLD,
    Clock,
    CycleStats,
    FatalError,
    Runner,
    Watchdog,
    first_deadline,
    next_deadline,
)
from promcsv.scraper import ScrapeError
from promcsv.uploader import UploadError, Uploader

BODY = "# TYPE m1 gauge\nm1 1\nm2 2\n"


class FakeClock:
    def __init__(self, mono=0.0, wall=1_000_000.0):
        self._mono = mono
        self._wall = wall

    def clock(self) -> Clock:
        return Clock(
            mono=lambda: self._mono,
            wall=lambda: self._wall,
            utcnow=lambda: datetime.fromtimestamp(self._wall, tz=timezone.utc),
        )

    def advance(self, s: float) -> None:
        self._mono += s
        self._wall += s


class FakeScraper:
    """fetch() returns canned text, raises canned errors, or blocks on an Event."""

    def __init__(self, bodies=None, errors=None, block_on=None):
        self.bodies = bodies or {}
        self.errors = errors or {}
        self.block_on = block_on or {}
        self.calls: dict[str, int] = {}
        self.lock = threading.Lock()

    def fetch(self, target: Target) -> str:
        with self.lock:
            self.calls[target.label] = self.calls.get(target.label, 0) + 1
        event = self.block_on.get(target.label)
        if event is not None:
            event.wait()
        err = self.errors.get(target.label)
        if err is not None:
            raise err
        return self.bodies.get(target.label, BODY)

    def close(self):
        pass


class FakeUploader(Uploader):
    def __init__(self, exceptions=None, on_upload=None):
        self.calls: list[str] = []
        self.exceptions = list(exceptions or [])
        self.on_upload = on_upload

    def upload(self, path, label):
        self.calls.append(path.name)
        if self.on_upload:
            self.on_upload()
        if self.exceptions:
            exc = self.exceptions.pop(0)
            if exc is not None:
                raise exc

    def close(self):
        pass


def targets_cfg(make_config, tmp_path, labels, **extra):
    return make_config(
        {
            "output_dir": str(tmp_path / "out"),
            "scrape_interval": "5m",
            "scrape_timeout": "2s",
            "targets": [
                {"label": lb, "url": f"http://127.0.0.1:1/{lb}"} for lb in labels
            ],
            **extra,
        }
    )


def make_runner(cfg, scraper=None, uploader=None, fc=None, wd=None, real_clock=False):
    # A frozen FakeClock never expires the scrape-collection deadline, so tests
    # with deliberately stuck futures must use the real clock.
    fc = fc or FakeClock()
    r = Runner(
        cfg,
        scraper=scraper or FakeScraper(),
        uploader=uploader,
        clock=Clock() if real_clock else fc.clock(),
        watchdog=wd or Watchdog(env={}),
    )
    r.start()
    return r, fc


# ------------------------------------------------------------- scheduling math


def test_first_deadline_aligns_to_boundary():
    # wall 1000 with 300s interval -> next boundary 1200, i.e. 200s away
    assert first_deadline(now_mono=50.0, now_wall=1000.0, interval=300.0) == 250.0


def test_next_deadline_normal_advance_no_reason():
    # prev 100 + 300 = 400; implied wall = 290 + (400-90) = 600 -> exactly aligned
    deadline, reason = next_deadline(100.0, now_mono=90.0, now_wall=290.0, interval=300.0)
    assert deadline == 400.0
    assert reason is None


def test_next_deadline_overrun_skips_missed_ticks():
    deadline, reason = next_deadline(100.0, now_mono=450.0, now_wall=650.0, interval=300.0)
    # overrun -> now+interval=750, implied wall 950, nearest 900, skew 50 -> snapped to boundary 900
    assert reason == "overrun"
    assert deadline == 450.0 + (900.0 - 650.0)


def test_next_deadline_realigns_after_vm_pause():
    # monotonic frozen at 95, wall jumped ahead to 10000 (mid-boundary)
    deadline, reason = next_deadline(100.0, now_mono=95.0, now_wall=10000.0, interval=300.0)
    assert reason == "realign"
    assert deadline == 95.0 + (10200.0 - 10000.0)


def test_next_deadline_subthreshold_skew_no_churn():
    # implied wall 603, nearest 600, skew 3 < threshold -> untouched
    assert ALIGN_SKEW_THRESHOLD > 3
    deadline, reason = next_deadline(100.0, now_mono=90.0, now_wall=293.0, interval=300.0)
    assert deadline == 400.0
    assert reason is None


# ------------------------------------------------------------------ run_cycle


def test_happy_path_three_targets(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a", "b", "c"])
    up = FakeUploader()
    r, _ = make_runner(cfg, uploader=up)
    stats = r.run_cycle()
    assert stats.targets_ok == 3
    assert stats.written == 3
    assert stats.uploaded == 3
    assert len(list(r.dirs.uploaded.glob("*.csv"))) == 3
    assert len(list(r.dirs.ready.glob("*.csv"))) == 0
    assert any("cycle: targets 3/3" in m for m in caplog.messages)


def test_one_target_failing_isolated(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a", "b", "c"])
    scraper = FakeScraper(errors={"b": ScrapeError("connection refused")})
    r, _ = make_runner(cfg, scraper=scraper, uploader=None)
    stats = r.run_cycle()
    assert stats.targets_ok == 2
    assert stats.written == 2
    names = {p.name.split("_")[0] for p in r.dirs.ready.glob("*.csv")}
    assert names == {"a", "c"}
    assert any("b: scrape failed" in m and "connection refused" in m for m in caplog.messages)


def test_once_exit_codes(make_config, tmp_path, monkeypatch):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(errors={"a": ScrapeError("down")})
    r = Runner(cfg, scraper=scraper, uploader=None, watchdog=Watchdog(env={}))
    assert r.run(once=True, install_signals=False) == 1

    cfg2 = targets_cfg(make_config, tmp_path, ["a"], output_dir=str(tmp_path / "out2"))
    r2 = Runner(cfg2, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    assert r2.run(once=True, install_signals=False) == 0


def test_state_change_logging(make_config, tmp_path, caplog):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(errors={"a": ScrapeError("boom")})
    r, _ = make_runner(cfg, scraper=scraper, uploader=None)

    caplog.set_level(logging.INFO)
    r.run_cycle()
    errors = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(errors) == 1 and "a: scrape failed" in errors[0].message

    caplog.clear()
    for _ in range(8):  # cycles 2..9: silent
        r.run_cycle()
    assert not [rec for rec in caplog.records if rec.levelno == logging.ERROR]

    caplog.clear()
    r.run_cycle()  # cycle 10: reminder
    errors = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(errors) == 1 and "still failing (cycle 10)" in errors[0].message

    caplog.clear()
    scraper.errors.clear()  # recovery
    r.run_cycle()
    assert any("a: scrape ok after 10 failed cycles" in m for m in caplog.messages)
    assert r.states["a"].consecutive_failures == 0


def test_uploader_none_files_stay_in_ready(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r, _ = make_runner(cfg, uploader=None)
    r.run_cycle()
    assert len(list(r.dirs.ready.glob("*.csv"))) == 1
    assert len(list(r.dirs.uploaded.glob("*.csv"))) == 0


def _seed_ready(r, names):
    for name in names:
        (r.dirs.ready / name).write_text("timestamp,metric,type,labels,value\n")


def test_retryable_failure_aborts_pass_then_retries_oldest_first(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})  # produces no CSV (0 samples)
    up = FakeUploader(exceptions=[UploadError("s3 down", retryable=True)])
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv"])

    stats = r.run_cycle()
    assert stats.uploaded == 0
    assert up.calls == ["a_20260101T000000Z.csv"]  # aborted on first
    assert len(list(r.dirs.ready.glob("*.csv"))) == 2
    assert r.health.consecutive_retryable_failures == 1
    assert any("upload failed (will retry next cycle)" in m for m in caplog.messages)

    up.calls.clear()
    caplog.clear()
    stats = r.run_cycle()  # exceptions exhausted -> success, oldest first
    assert up.calls == ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv"]
    assert stats.uploaded == 2
    assert r.health.consecutive_retryable_failures == 0
    assert any("upload ok after 1 failed cycles" in m for m in caplog.messages)


def test_permanent_failure_skips_and_continues(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader(exceptions=[UploadError("AccessDenied", retryable=False), None])
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv"])

    stats = r.run_cycle()
    assert up.calls == ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv"]
    assert stats.uploaded == 1  # second file made it
    assert [p.name for p in r.dirs.ready.glob("*.csv")] == ["a_20260101T000000Z.csv"]
    perm_errors = [m for m in caplog.messages if "permanent upload failure" in m]
    assert len(perm_errors) == 1
    assert r.health.permanent_failures == {"a_20260101T000000Z.csv": 1}

    # second cycle, same permanent failure: no repeated ERROR (state-change logging)
    up.exceptions = [UploadError("AccessDenied", retryable=False)]
    caplog.clear()
    r.run_cycle()
    assert not [m for m in caplog.messages if "permanent upload failure" in m]
    assert r.health.permanent_failures["a_20260101T000000Z.csv"] == 2

    # file removed externally -> pruned from state
    (r.dirs.ready / "a_20260101T000000Z.csv").unlink()
    r.run_cycle()
    assert r.health.permanent_failures == {}


def test_upload_budget_timeboxes_pass(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])  # interval 300s -> budget 150s
    scraper = FakeScraper(bodies={"a": ""})
    fc = FakeClock()
    up = FakeUploader(on_upload=lambda: fc.advance(100.0))
    r, _ = make_runner(cfg, scraper=scraper, uploader=up, fc=fc)
    _seed_ready(
        r,
        [
            "a_20260101T000000Z.csv",
            "a_20260101T000500Z.csv",
            "a_20260101T001000Z.csv",
        ],
    )
    stats = r.run_cycle()
    assert stats.uploaded == 2  # third attempt would start past the 150s budget
    assert any("upload budget exhausted; 1 files remain" in m for m in caplog.messages)
    assert len(list(r.dirs.ready.glob("*.csv"))) == 1

    caplog.clear()
    stats = r.run_cycle()  # drain completes next cycle
    assert stats.uploaded == 1
    assert len(list(r.dirs.ready.glob("*.csv"))) == 0


def test_filters_applied_end_to_end(make_config, tmp_path):
    cfg = targets_cfg(
        make_config, tmp_path, ["a"], metric_filters={"exclude": ["^process_"]}
    )
    scraper = FakeScraper(bodies={"a": "process_cpu 1\nmme_session 2\n"})
    r, _ = make_runner(cfg, scraper=scraper, uploader=None)
    stats = r.run_cycle()
    assert stats.rows == 1
    content = next(r.dirs.ready.glob("*.csv")).read_text()
    assert "mme_session" in content and "process_cpu" not in content


def test_identical_cycle_time_across_files(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a", "b"])
    r, _ = make_runner(cfg, uploader=None)
    r.run_cycle()
    files = sorted(r.dirs.ready.glob("*.csv"))
    assert len(files) == 2
    stamps = {f.name.rsplit("_", 1)[-1] for f in files}
    assert len(stamps) == 1
    ts_cols = {f.read_text().splitlines()[1].split(",")[0] for f in files}
    assert len(ts_cols) == 1


def test_stop_event_aborts_cycle_cleanly(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a", "b"])
    r, _ = make_runner(cfg, uploader=None)
    r.stop.set()
    stats = r.run_cycle()  # must not raise, must not escalate stragglers
    assert stats.written == 0


def test_status_json_schema_and_health(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a", "b"])
    scraper = FakeScraper(errors={"b": ScrapeError("down")})
    up = FakeUploader()
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    r.run_cycle()

    doc = json.loads((r.dirs.root / "status.json").read_text())
    assert doc["version"]
    assert doc["last_cycle"].endswith("Z")
    assert doc["targets"]["a"]["consecutive_failures"] == 0
    assert doc["targets"]["a"]["last_success"] == doc["last_cycle"]
    assert doc["targets"]["b"]["consecutive_failures"] == 1
    assert doc["targets"]["b"]["last_success"] is None
    assert doc["upload"]["last_success"] is not None
    assert doc["upload"]["consecutive_retryable_failures"] == 0
    assert doc["upload"]["permanent_failures_pending"] == 0
    assert doc["ready_backlog"] == 0
    assert doc["uploaded_this_cycle"] == 1
    assert not list(r.dirs.tmp.glob("*.part"))  # atomic replace left nothing behind


def test_status_json_upload_null_when_no_uploader(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r, _ = make_runner(cfg, uploader=None)
    r.run_cycle()
    doc = json.loads((r.dirs.root / "status.json").read_text())
    assert doc["upload"] is None
    assert doc["ready_backlog"] == 1


# ------------------------------------------------------------------- watchdog


@pytest.fixture
def notify_socket(tmp_path):
    path = tmp_path / "notify.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(str(path))
    sock.settimeout(0.2)
    yield str(path), sock
    sock.close()


def _drain(sock):
    msgs = []
    while True:
        try:
            msgs.append(sock.recv(64))
        except socket.timeout:
            return msgs


def test_watchdog_noop_without_env():
    wd = Watchdog(env={})
    wd.ready()
    wd.ping()
    wd.checkpoint()
    wd.wait(threading.Event(), 0.01)
    wd.close()


def test_watchdog_ready_and_cycle_ping(notify_socket):
    path, sock = notify_socket
    wd = Watchdog(env={"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "1000000"})
    wd.ready()
    wd.ping()
    msgs = _drain(sock)
    assert b"READY=1" in msgs and b"WATCHDOG=1" in msgs
    wd.close()


def test_watchdog_pings_during_long_upload_pass(make_config, tmp_path, notify_socket):
    path, sock = notify_socket
    fc = FakeClock()
    # 60s watchdog -> 30s ping period; each upload advances the fake clock 100s
    wd = Watchdog(env={"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "60000000"}, clock=fc.clock())
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="30m", scrape_timeout="2s")
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader(on_upload=lambda: fc.advance(100.0))
    r, _ = make_runner(cfg, scraper=scraper, uploader=up, fc=fc, wd=wd)
    _seed_ready(r, [f"a_2026010{i}T000000Z.csv" for i in range(1, 6)])
    r.run_cycle()
    pings = [m for m in _drain(sock) if m == b"WATCHDOG=1"]
    assert len(pings) >= 4  # one between each file at minimum


def test_watchdog_pings_during_wait(notify_socket):
    path, sock = notify_socket
    wd = Watchdog(env={"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "200000"})  # 0.1s period
    wd.wait(threading.Event(), 0.35)
    pings = [m for m in _drain(sock) if m == b"WATCHDOG=1"]
    assert len(pings) >= 2
    wd.close()


# ------------------------------------------------------------ straggler valve


def stuck_scraper(labels_stuck, bodies=None):
    events = {lb: threading.Event() for lb in labels_stuck}
    return FakeScraper(bodies=bodies or {}, block_on=events), events


def test_straggler_not_resubmitted_then_three_cycle_escalation(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(
        make_config, tmp_path, ["stuck", "ok1", "ok2"], scrape_timeout="1s", scrape_interval="10s"
    )
    scraper, events = stuck_scraper(["stuck"])
    r, _ = make_runner(cfg, scraper=scraper, uploader=None, real_clock=True)
    try:
        r.run_cycle()  # straggler born (live=1 < max_workers-1=2)
        assert r.states["stuck"].straggler is not None
        assert scraper.calls["stuck"] == 1

        r.run_cycle()  # skipped, not resubmitted
        assert scraper.calls["stuck"] == 1
        assert r.states["stuck"].straggler_cycles == 2

        with pytest.raises(FatalError):  # third consecutive cycle -> fatal
            r.run_cycle()
        crit = [rec for rec in caplog.records if rec.levelno == logging.CRITICAL]
        assert crit and "stuck" in crit[-1].message
    finally:
        events["stuck"].set()
        r.close()


def test_straggler_count_escalation(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(
        make_config, tmp_path, ["s1", "s2", "ok"], scrape_timeout="1s", scrape_interval="10s"
    )
    scraper, events = stuck_scraper(["s1", "s2"])
    r, _ = make_runner(cfg, scraper=scraper, uploader=None, real_clock=True)
    try:
        with pytest.raises(FatalError):  # live stragglers = 2 >= max_workers-1
            r.run_cycle()
    finally:
        for e in events.values():
            e.set()
        r.close()


def test_straggler_late_completion_retires(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(
        make_config, tmp_path, ["stuck", "ok1", "ok2"], scrape_timeout="1s", scrape_interval="10s"
    )
    scraper, events = stuck_scraper(["stuck"])
    r, _ = make_runner(cfg, scraper=scraper, uploader=None, real_clock=True)
    try:
        r.run_cycle()
        assert r.states["stuck"].straggler is not None
        events["stuck"].set()  # thread returns late
        r.states["stuck"].straggler.result(timeout=5)
        events["stuck"].clear()
        scraper.block_on.pop("stuck")  # behaves normally from now on

        r.run_cycle()
        assert r.states["stuck"].straggler is None
        assert r.states["stuck"].straggler_cycles == 0
        assert scraper.calls["stuck"] == 2  # resubmitted after retirement
        assert any("finally returned" in m for m in caplog.messages)
    finally:
        for e in events.values():
            e.set()
        r.close()


def test_fatal_hard_exit_path(make_config, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    exits = []
    monkeypatch.setattr(runner_mod, "_hard_exit", lambda code: exits.append(code))
    cfg = targets_cfg(
        make_config, tmp_path, ["s1", "s2", "ok"], scrape_timeout="1s", scrape_interval="10s"
    )
    scraper, events = stuck_scraper(["s1", "s2"])
    r = Runner(cfg, scraper=scraper, uploader=None, watchdog=Watchdog(env={}))
    try:
        assert r.run(once=True, install_signals=False) == 1
        assert exits == [1]  # stuck threads force a hard exit after cleanup
    finally:
        for e in events.values():
            e.set()


# ------------------------------------------------------- error-path guards


def test_watchdog_send_tolerates_dead_socket(tmp_path):
    wd = Watchdog(env={"NOTIFY_SOCKET": str(tmp_path / "gone.sock")})
    wd.ready()  # ENOENT swallowed: liveness plumbing must never kill the daemon
    wd.ping()
    wd.close()


def test_close_before_start_is_safe(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    Runner(cfg, uploader=None, watchdog=Watchdog(env={})).close()


def test_csv_write_failure_isolated(make_config, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a", "b"])
    r, _ = make_runner(cfg, uploader=None)
    real_write = runner_mod.write_csv
    monkeypatch.setattr(
        runner_mod,
        "write_csv",
        lambda samples, label, *a, **k: (_ for _ in ()).throw(OSError("disk full"))
        if label == "a"
        else real_write(samples, label, *a, **k),
    )
    stats = r.run_cycle()
    assert stats.targets_ok == 1  # b unaffected
    assert any("a: writing CSV failed" in m for m in caplog.messages)
    assert r.states["a"].consecutive_failures == 1


def test_upload_pass_unexpected_exception_guarded(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])

    class BrokenUploader(Uploader):
        def upload(self, path, label):
            raise RuntimeError("bug")

    r, _ = make_runner(cfg, uploader=BrokenUploader())
    stats = r.run_cycle()  # must not raise
    assert stats.uploaded == 0
    assert any("upload pass failed unexpectedly" in m for m in caplog.messages)


def test_upload_pass_fatal_error_propagates(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r, _ = make_runner(cfg, uploader=FakeUploader())

    def fatal(cycle_start):
        raise FatalError("escalate")

    r._upload_pass = fatal
    with pytest.raises(FatalError):
        r.run_cycle()


def test_retention_sweep_failure_guarded(make_config, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r, _ = make_runner(cfg, uploader=None)
    monkeypatch.setattr(
        runner_mod, "sweep_retention", lambda *a, **k: (_ for _ in ()).throw(OSError("io"))
    )
    r.run_cycle()  # must not raise
    assert any("retention sweep failed" in m for m in caplog.messages)


def test_status_write_failure_guarded(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r, _ = make_runner(cfg, uploader=None)
    r._write_status = lambda state="running": (_ for _ in ()).throw(OSError("disk full"))
    r.run_cycle()  # must not raise
    assert any("status.json write failed" in m for m in caplog.messages)


def test_scrape_worker_programming_error_isolated(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a", "b"])
    scraper = FakeScraper(errors={"a": RuntimeError("bug in worker")})
    r, _ = make_runner(cfg, scraper=scraper, uploader=None)
    stats = r.run_cycle()
    assert stats.targets_ok == 1
    assert any("a: scrape worker crashed" in m for m in caplog.messages)


def test_pool_exhaustion_cancels_queued_futures(make_config, tmp_path):
    labels_stuck = [f"s{i}" for i in range(8)]  # saturate max_workers=8
    labels = labels_stuck + ["q1", "q2"]
    cfg = targets_cfg(make_config, tmp_path, labels, scrape_timeout="1s", scrape_interval="10s")
    scraper, events = stuck_scraper(labels_stuck)
    r, _ = make_runner(cfg, scraper=scraper, uploader=None, real_clock=True)
    try:
        results = r._scrape_all()
        queued = [v for k, v in results.items() if k in ("q1", "q2")]
        assert all("did not start" in v for v in queued)
    finally:
        for e in events.values():
            e.set()
        r.close()


def test_malformed_lines_warned_but_file_still_written(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": "!!!garbage!!!\nmme_session 2\n"})
    r, _ = make_runner(cfg, scraper=scraper, uploader=None)
    stats = r.run_cycle()
    assert stats.written == 1 and stats.rows == 1
    assert any("skipped 1 malformed" in m for m in caplog.messages)


def test_unrecognized_file_in_ready_skipped(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader()
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["notours.csv", "a_20260101T000000Z.csv"])
    stats = r.run_cycle()
    assert stats.uploaded == 1
    assert up.calls == ["a_20260101T000000Z.csv"]
    assert any("unrecognized file" in m and "notours.csv" in m for m in caplog.messages)
    assert (r.dirs.ready / "notours.csv").exists()  # left for retention, never uploaded


def test_stop_during_upload_pass_breaks_out(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    ref = {}
    up = FakeUploader(on_upload=lambda: ref["r"].stop.set())
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    ref["r"] = r
    _seed_ready(r, ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv"])
    stats = r.run_cycle()
    assert stats.uploaded == 1  # second file not attempted after stop
    assert up.calls == ["a_20260101T000000Z.csv"]


def test_retryable_upload_reminder_every_tenth(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader(exceptions=[UploadError("down", retryable=True)] * 10)
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv"])
    for _ in range(9):
        r.run_cycle()
    caplog.clear()
    r.run_cycle()
    assert any("upload still failing (cycle 10)" in m for m in caplog.messages)


def test_permanent_upload_reminder_every_tenth(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader(exceptions=[UploadError("denied", retryable=False)] * 10)
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv"])
    for _ in range(9):
        r.run_cycle()
    caplog.clear()
    r.run_cycle()
    assert any("permanent upload failure (attempt 10)" in m for m in caplog.messages)


# ----------------------------------------------------------------- live loop


class StopAfterFetchScraper(FakeScraper):
    """Sets the runner's stop event during fetch, optionally jumping the clock."""

    def __init__(self, runner_ref, fc=None, jump_mono=0.0, jump_wall=0.0):
        super().__init__(bodies={})
        self.runner_ref = runner_ref
        self.fc = fc
        self.jump_mono = jump_mono
        self.jump_wall = jump_wall

    def fetch(self, target):
        if self.fc is not None:
            self.fc._mono += self.jump_mono
            self.fc._wall += self.jump_wall
        self.runner_ref["r"].stop.set()
        return BODY


def test_loop_overrun_logged_and_signals_installed(make_config, tmp_path, caplog):
    import signal as signal_mod

    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="5m")
    fc = FakeClock(mono=0.0, wall=299.99)  # 0.01s to the boundary: alignment wait skipped
    ref = {}
    scraper = StopAfterFetchScraper(ref, fc=fc, jump_mono=700.0, jump_wall=700.0)
    r = Runner(cfg, scraper=scraper, uploader=None, clock=fc.clock(), watchdog=Watchdog(env={}))
    ref["r"] = r
    old_term = signal_mod.getsignal(signal_mod.SIGTERM)
    old_int = signal_mod.getsignal(signal_mod.SIGINT)
    try:
        assert r.run(once=False, install_signals=True) == 0
    finally:
        signal_mod.signal(signal_mod.SIGTERM, old_term)
        signal_mod.signal(signal_mod.SIGINT, old_int)
    assert any("cycle overran the interval" in m for m in caplog.messages)
    assert any("shutting down" in m for m in caplog.messages)


def test_loop_realign_logged(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="5m")
    fc = FakeClock(mono=0.0, wall=299.99)
    ref = {}
    scraper = StopAfterFetchScraper(ref, fc=fc, jump_mono=0.0, jump_wall=1000.0)  # NTP step
    r = Runner(cfg, scraper=scraper, uploader=None, clock=fc.clock(), watchdog=Watchdog(env={}))
    ref["r"] = r
    assert r.run(once=False, install_signals=False) == 0
    assert any("re-aligned schedule" in m for m in caplog.messages)


def test_loop_normal_iteration_no_reason(make_config, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="5m")
    fc = FakeClock(mono=0.0, wall=299.99)
    ref = {}
    scraper = StopAfterFetchScraper(ref, fc=fc)  # no clock jump: aligned, no overrun
    r = Runner(cfg, scraper=scraper, uploader=None, clock=fc.clock(), watchdog=Watchdog(env={}))
    ref["r"] = r
    assert r.run(once=False, install_signals=False) == 0
    assert not any("overran" in m or "re-aligned" in m for m in caplog.messages)


def test_on_signal_sets_stop(make_config, tmp_path, caplog):
    import signal as signal_mod

    caplog.set_level(logging.INFO)
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    r._on_signal(signal_mod.SIGTERM, None)
    assert r.stop.is_set()
    assert any("received signal SIGTERM" in m for m in caplog.messages)


def test_module_level_run_wrapper(make_config, tmp_path):
    # real Scraper against an unreachable port: fails fast, --once exits 1
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_timeout="1s", scrape_interval="10s")
    assert runner_mod.run(cfg, once=True, install_signals=False) == 1


def test_signal_handler_stops_loop(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="1h")
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    result = {}

    def go():
        result["code"] = r.run(once=False, install_signals=False)

    t = threading.Thread(target=go)
    t.start()
    time.sleep(0.3)
    r.stop.set()
    t.join(timeout=10)
    assert not t.is_alive()
    assert result["code"] == 0


# --------------------------------------------------- v1.1: gzip + last_failure


def test_mixed_extension_backlog_uploaded_in_order(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    up = FakeUploader()
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv.gz"])
    stats = r.run_cycle()
    assert up.calls == ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv.gz"]
    assert stats.uploaded == 2
    assert stats.backlog == 0
    names = sorted(p.name for p in r.dirs.uploaded.iterdir())
    assert names == ["a_20260101T000000Z.csv", "a_20260101T000500Z.csv.gz"]


def test_compress_wired_through_config(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"], csv={"compress": "gzip"})
    r, _ = make_runner(cfg, uploader=None)
    stats = r.run_cycle()
    files = list(r.dirs.ready.iterdir())
    assert len(files) == 1 and files[0].name.endswith(".csv.gz")
    assert stats.backlog == 1  # gz files counted in the backlog


def test_status_last_failure_set_and_cleared(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    auth_err = UploadError("Authentication failed.", retryable=True)
    auth_err.kind = "AuthenticationException"
    up = FakeUploader(exceptions=[auth_err])
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv"])

    r.run_cycle()
    doc = json.loads((r.dirs.root / "status.json").read_text())
    lf = doc["upload"]["last_failure"]
    assert lf["kind"] == "AuthenticationException"
    assert "Authentication failed." in lf["detail"]
    assert lf["at"].endswith("Z")

    r.run_cycle()  # exceptions exhausted -> success clears last_failure
    doc = json.loads((r.dirs.root / "status.json").read_text())
    assert doc["upload"]["last_failure"] is None


def test_last_failure_detail_truncated_first_line(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    scraper = FakeScraper(bodies={"a": ""})
    err = UploadError("line one " + "x" * 400 + "\nline two", retryable=False)
    up = FakeUploader(exceptions=[err])
    r, _ = make_runner(cfg, scraper=scraper, uploader=up)
    _seed_ready(r, ["a_20260101T000000Z.csv"])
    r.run_cycle()
    lf = r.health.last_failure
    assert "\n" not in lf["detail"]
    assert len(lf["detail"]) <= 200
    assert lf["kind"] is None  # UploadError without kind (pre-populated attr absent)


# ------------------------------------------------ v1.2: status.json lifecycle


class StatusPeekScraper(FakeScraper):
    """Reads status.json during fetch - captures the startup write before cycle 1."""

    def __init__(self, runner_ref):
        super().__init__(bodies={})
        self.runner_ref = runner_ref
        self.peeked = None

    def fetch(self, target):
        r = self.runner_ref["r"]
        if self.peeked is None:
            self.peeked = json.loads((r.dirs.root / "status.json").read_text())
        return BODY


def test_startup_status_write_measures_disk_backlog(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    ref = {}
    scraper = StatusPeekScraper(ref)
    r = Runner(cfg, scraper=scraper, uploader=None, watchdog=Watchdog(env={}))
    ref["r"] = r
    # Pre-populate ready/ (a restart after an upload outage has a real backlog)
    out = tmp_path / "out"
    (out / "ready").mkdir(parents=True)
    for i in range(3):
        (out / "ready" / f"a_2026010{i + 1}T000000Z.csv").write_text("x")

    assert r.run(once=True, install_signals=False) == 0
    doc = scraper.peeked  # captured between the startup write and cycle 1
    assert doc["state"] == "running"
    assert doc["last_cycle"] is None
    assert doc["last_cycle_duration_seconds"] is None
    assert doc["started_at"] is not None
    assert doc["stopped_at"] is None and doc["stop_reason"] is None
    assert doc["ready_backlog"] == 3  # measured from disk, not zeroed


def test_once_leaves_state_stopped(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    assert r.run(once=True, install_signals=False) == 0
    doc = json.loads((r.dirs.root / "status.json").read_text())
    assert doc["state"] == "stopped"
    assert doc["stop_reason"] == "once complete"
    assert doc["stopped_at"] is not None
    assert doc["last_cycle"] is not None  # the cycle's data is preserved in the final doc


def test_signal_stop_records_reason(make_config, tmp_path):
    import signal as signal_mod

    cfg = targets_cfg(make_config, tmp_path, ["a"], scrape_interval="1h")
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    result = {}
    t = threading.Thread(target=lambda: result.update(code=r.run(once=False, install_signals=False)))
    t.start()
    time.sleep(0.3)
    r._on_signal(signal_mod.SIGTERM, None)
    t.join(timeout=10)
    assert result["code"] == 0
    doc = json.loads((r.dirs.root / "status.json").read_text())
    assert doc["state"] == "stopped"
    assert doc["stop_reason"] == "signal SIGTERM"
    assert doc["started_at"] is not None


def test_fatal_exit_records_reason(make_config, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(runner_mod, "_hard_exit", lambda code: None)
    cfg = targets_cfg(
        make_config, tmp_path, ["s1", "s2", "ok"], scrape_timeout="1s", scrape_interval="10s"
    )
    scraper, events = stuck_scraper(["s1", "s2"])
    r = Runner(cfg, scraper=scraper, uploader=None, watchdog=Watchdog(env={}))
    try:
        assert r.run(once=True, install_signals=False) == 1
        doc = json.loads((r.dirs.root / "status.json").read_text())
        assert doc["state"] == "stopped"
        assert doc["stop_reason"].startswith("fatal:")
    finally:
        for e in events.values():
            e.set()


def test_shutdown_status_write_failure_swallowed(make_config, tmp_path):
    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    r._write_status = lambda state="running": (_ for _ in ()).throw(OSError("disk full"))
    assert r.run(once=True, install_signals=False) == 0  # no exception escapes


def test_first_deadline_non_hour_divisor_interval():
    # 7m (420s) does not divide the hour; boundaries are epoch multiples of 420
    assert first_deadline(now_mono=0.0, now_wall=1000.0, interval=420.0) == 260.0  # next: 1260


def test_on_signal_sigint_reason(make_config, tmp_path):
    import signal as signal_mod

    cfg = targets_cfg(make_config, tmp_path, ["a"])
    r = Runner(cfg, scraper=FakeScraper(), uploader=None, watchdog=Watchdog(env={}))
    r._on_signal(signal_mod.SIGINT, None)
    assert r.stop.is_set()
    assert r.stop_reason == "signal SIGINT"
