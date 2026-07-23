"""Main loop: scheduling, concurrent scraping, upload pass, retention, liveness.

Design invariants:
- Cadence is monotonic-clock based, wall-clock aligned, and re-aligns after
  monotonic/wall skew (VM pause, NTP step).
- No code path runs longer than WATCHDOG_USEC/2 without a watchdog ping.
- A hung scrape thread can't be killed; the straggler valve escalates to a
  process restart (systemd) before the pool silently depletes.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import os
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from . import __version__
from .config import Config, Target
from .csvwriter import write_csv
from .lifecycle import (
    Dirs,
    SingleInstanceLock,
    ensure_dirs,
    list_csvs,
    mark_uploaded,
    parse_filename,
    sweep_retention,
)
from .promtext import ParseResult, parse_metrics
from .scraper import Scraper, ScrapeError
from .uploader import UploadError, Uploader, make_uploader

log = logging.getLogger(__name__)

REMINDER_EVERY = 10          # repeat a persisting-failure log line every Nth cycle
ALIGN_SKEW_THRESHOLD = 5.0   # seconds of monotonic/wall divergence before re-aligning
STRAGGLER_MAX_CYCLES = 3     # a target stuck this many consecutive cycles is fatal
UPLOAD_BUDGET_FACTOR = 0.5   # upload pass may use at most this fraction of the interval
_UNSET = object()


class FatalError(Exception):
    """Unrecoverable condition already logged at CRITICAL; process must exit 1."""


@dataclass
class Clock:
    """Injectable time sources (tests replace these)."""

    mono: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc)


class Watchdog:
    """sd_notify liveness: READY=1 at startup, WATCHDOG=1 on a time-driven cadence.

    No-op when NOTIFY_SOCKET is unset (foreground, --once). The ping period is
    WATCHDOG_USEC/2 so no correctly-running code path can miss the deadline.
    """

    def __init__(self, env=None, clock: Clock | None = None):
        env = os.environ if env is None else env
        self._clock = clock or Clock()
        self._sock = None
        self._addr = None
        addr = env.get("NOTIFY_SOCKET")
        if addr:
            self._addr = "\0" + addr[1:] if addr.startswith("@") else addr
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        usec = env.get("WATCHDOG_USEC")
        self.ping_period: float | None = int(usec) / 1e6 / 2 if usec else None
        self._last_ping = float("-inf")

    def _send(self, msg: bytes) -> None:
        if self._sock is None:
            return
        try:
            self._sock.sendto(msg, self._addr)
        except OSError:  # notify socket gone: never let liveness plumbing kill the daemon
            pass

    def ready(self) -> None:
        self._send(b"READY=1")
        self._last_ping = self._clock.mono()

    def ping(self) -> None:
        self._send(b"WATCHDOG=1")
        self._last_ping = self._clock.mono()

    def checkpoint(self) -> None:
        """Ping if a ping is due; call from inside any potentially long loop."""
        if self.ping_period is None:
            return
        if self._clock.mono() - self._last_ping >= self.ping_period:
            self.ping()

    def wait(self, stop: threading.Event, seconds: float) -> None:
        """Interruptible sleep that keeps pinging on cadence."""
        deadline = self._clock.mono() + seconds
        while not stop.is_set():
            remaining = deadline - self._clock.mono()
            if remaining <= 0:
                return
            chunk = remaining if self.ping_period is None else min(remaining, self.ping_period / 2)
            stop.wait(min(chunk, 60.0))
            self.checkpoint()

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()


def first_deadline(now_mono: float, now_wall: float, interval: float) -> float:
    """Monotonic deadline of the next wall-clock boundary of `interval`."""
    boundary = math.floor(now_wall / interval) * interval + interval
    return now_mono + (boundary - now_wall)


def next_deadline(
    prev_deadline: float, now_mono: float, now_wall: float, interval: float
) -> tuple[float, str | None]:
    """Advance the cycle deadline; returns (deadline, None | "overrun" | "realign").

    Pure function of its arguments so scheduling is table-testable. Re-aligns
    to wall-clock boundaries when the monotonic-derived deadline has drifted
    (VM pause froze CLOCK_MONOTONIC, or the wall clock was stepped).
    """
    deadline = prev_deadline + interval
    reason = None
    if deadline <= now_mono:
        deadline = now_mono + interval
        reason = "overrun"
    implied_wall = now_wall + (deadline - now_mono)
    nearest = round(implied_wall / interval) * interval
    if abs(implied_wall - nearest) > ALIGN_SKEW_THRESHOLD:
        deadline = first_deadline(now_mono, now_wall, interval)
        reason = reason or "realign"
    return deadline, reason


@dataclass
class TargetState:
    consecutive_failures: int = 0
    last_success: str | None = None
    straggler: concurrent.futures.Future | None = None
    straggler_cycles: int = 0


@dataclass
class UploadHealth:
    last_success: str | None = None
    consecutive_retryable_failures: int = 0
    permanent_failures: dict = field(default_factory=dict)  # filename -> consecutive count
    last_failure: dict | None = None  # {kind, detail, at}; None after a successful upload


@dataclass
class CycleStats:
    targets_ok: int = 0
    targets_total: int = 0
    rows: int = 0
    written: int = 0
    uploaded: int = 0
    backlog: int = 0
    duration: float = 0.0


def _log_target_failure(state: TargetState, label: str, err: str) -> None:
    state.consecutive_failures += 1
    n = state.consecutive_failures
    if n == 1:
        log.error("%s: scrape failed: %s", label, err)
    elif n % REMINDER_EVERY == 0:
        log.error("%s: still failing (cycle %d): %s", label, n, err)


def _log_target_success(state: TargetState, label: str, when: str) -> None:
    if state.consecutive_failures:
        log.info("%s: scrape ok after %d failed cycles", label, state.consecutive_failures)
    state.consecutive_failures = 0
    state.last_success = when


class Runner:
    """Owns the process-lifetime state: executor, scraper, uploader, per-target state."""

    def __init__(
        self,
        cfg: Config,
        *,
        scraper: Scraper | None = None,
        uploader: Uploader | None | object = _UNSET,
        clock: Clock | None = None,
        watchdog: Watchdog | None = None,
    ):
        self.cfg = cfg
        self.clock = clock or Clock()
        self.wd = watchdog or Watchdog(clock=self.clock)
        self._scraper_arg = scraper
        self._uploader_arg = uploader
        self.stop = threading.Event()
        self.states: dict[str, TargetState] = {t.label: TargetState() for t in cfg.targets}
        self.health = UploadHealth()
        self.started_at: str | None = None
        self.stop_reason: str | None = None
        self._last_cycle: tuple[str | None, CycleStats] = (None, CycleStats())
        self.max_workers = min(len(cfg.targets), 8)
        self.dirs: Dirs | None = None
        self.scraper: Scraper | None = None
        self.uploader: Uploader | None = None
        self.executor: concurrent.futures.ThreadPoolExecutor | None = None

    def start(self) -> None:
        """Build I/O components. Call only after the single-instance lock is held."""
        self.dirs = ensure_dirs(self.cfg.output_dir)
        self.scraper = self._scraper_arg or Scraper(self.cfg.scrape_timeout)
        self.uploader = (
            make_uploader(self.cfg.upload) if self._uploader_arg is _UNSET else self._uploader_arg
        )
        self.executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix="scrape"
        )

    def close(self) -> None:
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
        if self.scraper is not None:
            self.scraper.close()
        if self.uploader is not None:
            self.uploader.close()
        self.wd.close()

    def _has_live_stragglers(self) -> bool:
        return any(s.straggler is not None and not s.straggler.done() for s in self.states.values())

    # ------------------------------------------------------------------ cycle

    def run_cycle(self) -> CycleStats:
        cfg, clock = self.cfg, self.clock
        start_mono = clock.mono()
        cycle_time = clock.utcnow()
        when = cycle_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        stats = CycleStats(targets_total=len(cfg.targets))

        results = self._scrape_all()

        for target in cfg.targets:
            if self.stop.is_set():
                break
            state = self.states[target.label]
            outcome = results.get(target.label)
            if isinstance(outcome, ParseResult):
                try:
                    self._write_target(target, outcome, cycle_time, when, stats)
                    _log_target_success(state, target.label, when)
                    stats.targets_ok += 1
                except Exception:
                    log.exception("%s: writing CSV failed", target.label)
                    _log_target_failure(state, target.label, "CSV write error (see traceback)")
            else:
                _log_target_failure(state, target.label, str(outcome))

        self._check_stragglers()

        if self.uploader is not None:
            try:
                stats.uploaded = self._upload_pass(start_mono)
            except FatalError:
                raise
            except Exception:
                log.exception("upload pass failed unexpectedly")

        try:
            sweep_retention(self.dirs, cfg.retention, clock.wall(), self.uploader is not None)
        except Exception:
            log.exception("retention sweep failed")

        stats.backlog = len(list_csvs(self.dirs.ready))
        stats.duration = clock.mono() - start_mono
        self._prune_permanent_failures()
        self._last_cycle = (when, stats)
        self._write_status_safe()

        log.info(
            "cycle: targets %d/%d, rows %d, written %d, uploaded %d, backlog %d, %.1fs",
            stats.targets_ok, stats.targets_total, stats.rows, stats.written,
            stats.uploaded, stats.backlog, stats.duration,
        )
        self.wd.checkpoint()
        return stats

    def _scrape_all(self) -> dict[str, object]:
        """Scrape+parse all targets concurrently; returns label -> ParseResult | error string."""
        cfg, clock = self.cfg, self.clock
        results: dict[str, object] = {}
        futures: dict[concurrent.futures.Future, Target] = {}

        for target in cfg.targets:
            state = self.states[target.label]
            if state.straggler is not None:
                if state.straggler.done():
                    state.straggler = None
                    state.straggler_cycles = 0
                    log.info("%s: stuck scrape thread finally returned; resuming", target.label)
                else:
                    state.straggler_cycles += 1
                    results[target.label] = (
                        f"previous scrape still stuck (cycle {state.straggler_cycles})"
                    )
                    continue
            futures[self.executor.submit(self._scrape_one, target)] = target

        grace = 0.5 + 0.25 * cfg.scrape_timeout
        deadline = clock.mono() + cfg.scrape_timeout + grace
        pending = set(futures)
        while pending and not self.stop.is_set():
            remaining = deadline - clock.mono()
            if remaining <= 0:
                break
            wait_for = remaining if self.wd.ping_period is None else min(remaining, self.wd.ping_period / 2)
            done, pending = concurrent.futures.wait(pending, timeout=min(wait_for, 1.0))
            self.wd.checkpoint()
            for future in done:
                target = futures[future]
                try:
                    results[target.label] = future.result()
                except ScrapeError as e:
                    results[target.label] = str(e)
                except Exception as e:  # parser/programming error — visible, not fatal
                    log.exception("%s: scrape worker crashed", target.label)
                    results[target.label] = f"worker error: {e!r}"

        for future in pending:
            target = futures[future]
            if self.stop.is_set():
                future.cancel()
                results[target.label] = "shutdown requested"
            elif future.cancel():
                results[target.label] = "scrape did not start (worker pool exhausted)"
            else:
                state = self.states[target.label]
                state.straggler = future
                state.straggler_cycles = 1
                results[target.label] = "scrape timed out and its thread is stuck; abandoned"
        return results

    def _scrape_one(self, target: Target) -> ParseResult:
        return parse_metrics(self.scraper.fetch(target))

    def _write_target(
        self, target: Target, parsed: ParseResult, cycle_time: datetime, when: str, stats: CycleStats
    ) -> None:
        if parsed.skipped:
            log.warning("%s: skipped %d malformed exposition lines", target.label, parsed.skipped)
        samples = [s for s in parsed.samples if self.cfg.filters.keep(s.name)]
        if not samples:
            log.warning("%s: 0 samples after filtering; no CSV written", target.label)
            return
        # samples is non-empty here, so write_csv always produces a file
        write_csv(samples, target.label, cycle_time, self.cfg.csv, self.dirs)
        stats.rows += len(samples)
        stats.written += 1

    def _check_stragglers(self) -> None:
        if self.stop.is_set():
            return
        live = [
            label
            for label, s in self.states.items()
            if s.straggler is not None and not s.straggler.done()
        ]
        stuck_too_long = [
            label for label, s in self.states.items() if s.straggler_cycles >= STRAGGLER_MAX_CYCLES
        ]
        if len(live) >= max(1, self.max_workers - 1) or stuck_too_long:
            log.critical(
                "stuck scrape threads (targets: %s); worker pool depleting — exiting for a clean restart",
                ", ".join(sorted(set(live) | set(stuck_too_long))),
            )
            raise FatalError("stuck scrape threads")

    # ----------------------------------------------------------------- upload

    def _upload_pass(self, cycle_start_mono: float) -> int:
        budget_end = cycle_start_mono + self.cfg.scrape_interval * UPLOAD_BUDGET_FACTOR
        files = list_csvs(self.dirs.ready)
        uploaded = 0
        for i, path in enumerate(files):
            if self.stop.is_set():
                break
            if self.clock.mono() >= budget_end:
                log.info("upload budget exhausted; %d files remain for next cycles", len(files) - i)
                break
            self.wd.checkpoint()
            label = parse_filename(path.name)
            if label is None:
                log.warning("unrecognized file in ready/, skipping: %s", path.name)
                continue
            try:
                self.uploader.upload(path, label)
            except UploadError as e:
                # Machine-readable failure identity: lets external monitoring tell a
                # self-recovering outage from a needs-human halt (rotated password,
                # rekeyed host, broken bucket policy) that retries can never fix.
                self.health.last_failure = {
                    "kind": getattr(e, "kind", None),
                    "detail": str(e).splitlines()[0][:200],
                    "at": self.clock.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                if e.retryable:
                    self.health.consecutive_retryable_failures += 1
                    n = self.health.consecutive_retryable_failures
                    if n == 1:
                        log.error("upload failed (will retry next cycle): %s", e)
                    elif n % REMINDER_EVERY == 0:
                        log.error("upload still failing (cycle %d): %s", n, e)
                    else:
                        log.warning("upload pass aborted (attempt %d), retrying next cycle: %s", n, e)
                    return uploaded
                count = self.health.permanent_failures.get(path.name, 0) + 1
                self.health.permanent_failures[path.name] = count
                if count == 1 or count % REMINDER_EVERY == 0:
                    log.error("%s: permanent upload failure (attempt %d), skipping: %s", path.name, count, e)
                continue
            mark_uploaded(path, self.dirs)
            uploaded += 1
            self.health.permanent_failures.pop(path.name, None)
            if self.health.consecutive_retryable_failures:
                log.info(
                    "upload ok after %d failed cycles", self.health.consecutive_retryable_failures
                )
            self.health.consecutive_retryable_failures = 0
            self.health.last_success = self.clock.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            self.health.last_failure = None
        return uploaded

    def _prune_permanent_failures(self) -> None:
        if not self.health.permanent_failures:
            return
        present = {p.name for p in list_csvs(self.dirs.ready)}
        for name in list(self.health.permanent_failures):
            if name not in present:
                del self.health.permanent_failures[name]

    # ----------------------------------------------------------------- status

    def _write_status_safe(self, state: str = "running") -> None:
        """Status writes must never take the daemon down (disk full, etc.)."""
        try:
            self._write_status(state)
        except Exception:
            log.exception("status.json write failed")

    def _write_status(self, state: str = "running") -> None:
        when, stats = self._last_cycle
        stopped = state == "stopped"
        doc = {
            "version": __version__,
            "state": state,
            "started_at": self.started_at,
            "stopped_at": self.clock.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ") if stopped else None,
            "stop_reason": self.stop_reason if stopped else None,
            "last_cycle": when,
            "last_cycle_duration_seconds": round(stats.duration, 3) if when else None,
            "targets": {
                label: {
                    "last_success": s.last_success,
                    "consecutive_failures": s.consecutive_failures,
                }
                for label, s in self.states.items()
            },
            "upload": None
            if self.uploader is None
            else {
                "last_success": self.health.last_success,
                "consecutive_retryable_failures": self.health.consecutive_retryable_failures,
                "permanent_failures_pending": len(self.health.permanent_failures),
                "last_failure": self.health.last_failure,
            },
            "ready_backlog": stats.backlog,
            "uploaded_this_cycle": stats.uploaded,
        }
        tmp = self.dirs.tmp / "status.json.part"
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.dirs.root / "status.json")

    # ------------------------------------------------------------------- loop

    def run(self, once: bool = False, install_signals: bool = True) -> int:
        cfg = self.cfg
        if install_signals:
            signal.signal(signal.SIGTERM, self._on_signal)
            signal.signal(signal.SIGINT, self._on_signal)
        with SingleInstanceLock(cfg.output_dir):
            self.start()
            try:
                self.started_at = self.clock.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                # Startup status: state=running immediately (covers the alignment
                # wait). ready_backlog is disk truth, not per-process state - a
                # restart after an upload outage must not report a real backlog
                # as empty, so measure it instead of zeroing it.
                self._last_cycle = (None, CycleStats(backlog=len(list_csvs(self.dirs.ready))))
                self._write_status_safe()
                self.wd.ready()
                if once:
                    stats = self.run_cycle()
                    self.stop_reason = "once complete"
                    self._write_status_safe("stopped")
                    return 0 if stats.targets_ok > 0 else 1

                deadline = first_deadline(self.clock.mono(), self.clock.wall(), cfg.scrape_interval)
                wait_s = deadline - self.clock.mono()
                if wait_s > 0.05:
                    log.info("first cycle aligned to the next %gs boundary; waiting %.0fs",
                             cfg.scrape_interval, wait_s)
                    self.wd.wait(self.stop, wait_s)

                while not self.stop.is_set():
                    self.run_cycle()
                    deadline, reason = next_deadline(
                        deadline, self.clock.mono(), self.clock.wall(), cfg.scrape_interval
                    )
                    if reason == "overrun":
                        log.warning("cycle overran the interval; skipping missed ticks")
                    elif reason == "realign":
                        log.info("re-aligned schedule to wall-clock boundary (clock skew detected)")
                    self.wd.wait(self.stop, deadline - self.clock.mono())

                log.info("shutting down (stop requested); exit code 0")
                self.stop_reason = self.stop_reason or "stop requested"
                self._write_status_safe("stopped")
                return 0
            except FatalError as e:
                self.stop_reason = f"fatal: {e}"
                self._write_status_safe("stopped")
                return 1
            finally:
                self.close()
                if self._has_live_stragglers():
                    # Non-daemon stuck threads would block interpreter exit forever;
                    # a hard exit is the only way to actually terminate. Logged above.
                    log.warning("stuck worker threads present; forcing process exit")
                    logging.shutdown()
                    _hard_exit(1)

    def _on_signal(self, signum, frame) -> None:
        name = signal.Signals(signum).name
        log.info("received signal %s; finishing current work", name)
        self.stop_reason = f"signal {name}"
        self.stop.set()


def _hard_exit(code: int) -> None:  # module-level so tests can monkeypatch it
    os._exit(code)  # pragma: no cover - would terminate the test process


def run(cfg: Config, once: bool = False, install_signals: bool = True) -> int:
    return Runner(cfg).run(once=once, install_signals=install_signals)
