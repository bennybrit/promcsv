"""Output directory lifecycle.

Single-instance locking, the tmp/ready/uploaded subdirectory layout, cycle
filenames (build and parse), collision-safe destinations, and retention
sweeping of aged CSV files.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

_FILENAME_RE = re.compile(r"^(?P<label>.+)_(?P<ts>\d{8}T\d{6}Z)(_\d+)?\.csv(\.gz)?$")

CSV_GLOBS = ("*.csv", "*.csv.gz")  # disjoint: glob matches the full name


def list_csvs(directory: Path) -> list[Path]:
    """All cycle CSV files, compressed or not, sorted by name (oldest first)."""
    return sorted(p for pattern in CSV_GLOBS for p in directory.glob(pattern))


@dataclass(frozen=True)
class Dirs:
    """The output directory and its three lifecycle subdirectories."""

    root: Path
    tmp: Path
    ready: Path
    uploaded: Path


class LockHeldError(Exception):
    """Another promcsv instance already holds the output_dir lock."""


class SingleInstanceLock:
    """Context manager: exclusive flock on <output_dir>/.lock.

    Creates output_dir (parents included) so the lock can be taken before
    anything else. __enter__ raises LockHeldError if another process already
    holds the lock. The flock is released and the fd closed on __exit__,
    both on clean exit and on exception. The .lock file is never deleted.
    """

    def __init__(self, output_dir: Path):
        self.output_dir = Path(output_dir)
        self._fd: int = -1

    def __enter__(self) -> SingleInstanceLock:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.output_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise LockHeldError(
                "another promcsv instance is using this output_dir; "
                "stop it or point -c at a config with a different output_dir"
            ) from None
        self._fd = fd
        return self

    def __exit__(self, *exc: object) -> None:
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = -1


def ensure_dirs(output_dir: Path) -> Dirs:
    """Create tmp/, ready/ and uploaded/; purge stale tmp/*.part files (crash recovery)."""
    root = Path(output_dir)
    dirs = Dirs(root=root, tmp=root / "tmp", ready=root / "ready", uploaded=root / "uploaded")
    for sub in (dirs.tmp, dirs.ready, dirs.uploaded):
        sub.mkdir(parents=True, exist_ok=True)
    for stale in dirs.tmp.glob("*.part"):
        stale.unlink(missing_ok=True)
    return dirs


def make_filename(label: str, cycle_time: datetime, compress: bool = False) -> str:
    """Filename for one cycle's CSV; cycle_time is aware UTC."""
    ext = ".csv.gz" if compress else ".csv"
    return f"{label}_{cycle_time:%Y%m%dT%H%M%SZ}{ext}"


def parse_filename(name: str) -> str | None:
    """Extract the target label from a cycle CSV filename, or None if it doesn't match.

    Labels may contain underscores, so the timestamp (and optional collision
    suffix) is matched from the right.
    """
    m = _FILENAME_RE.match(name)
    return m.group("label") if m else None


def _split_ext(filename: str) -> tuple[str, str]:
    """Like os.path.splitext but treats .csv.gz as one extension."""
    if filename.endswith(".csv.gz"):
        return filename[: -len(".csv.gz")], ".csv.gz"
    return os.path.splitext(filename)


def unique_dest(directory: Path, filename: str) -> Path:
    """directory/filename if free, else with _1, _2, ... inserted before the extension."""
    dest = directory / filename
    stem, ext = _split_ext(filename)
    n = 0
    while dest.exists():
        n += 1
        dest = directory / f"{stem}_{n}{ext}"
    return dest


def mark_uploaded(path: Path, dirs: Dirs) -> Path:
    """Move a ready/ file into uploaded/ (collision-safe); returns the new path."""
    dest = unique_dest(dirs.uploaded, path.name)
    os.replace(path, dest)
    return dest


def _sweep_dir(directory: Path, cutoff: float) -> int:
    """Delete cycle CSV files (plain or gzipped) with st_mtime strictly below cutoff."""
    deleted = 0
    for f in list_csvs(directory):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                deleted += 1
        except FileNotFoundError:
            pass  # vanished between listdir and stat/unlink; fine
    return deleted


def sweep_retention(
    dirs: Dirs, retention_s: float, now: float, uploader_configured: bool
) -> tuple[int, int]:
    """Delete *.csv files strictly older than retention from ready/ and uploaded/.

    Returns (ready_deleted, uploaded_deleted). Deleting undelivered files from
    ready/ is a WARNING when an uploader is configured; with upload target
    "none" it is the designed lifecycle and logged at INFO.
    """
    cutoff = now - retention_s
    ready_deleted = _sweep_dir(dirs.ready, cutoff)
    uploaded_deleted = _sweep_dir(dirs.uploaded, cutoff)
    if uploaded_deleted:
        log.info(
            "retention: deleted %d uploaded CSV file(s) older than %gs",
            uploaded_deleted,
            retention_s,
        )
    if ready_deleted:
        if uploader_configured:
            log.warning(
                "retention: deleted %d ready CSV file(s) older than %gs "
                "that were never uploaded (undelivered data lost)",
                ready_deleted,
                retention_s,
            )
        else:
            log.info(
                "retention: deleted %d ready CSV file(s) older than %gs",
                ready_deleted,
                retention_s,
            )
    return ready_deleted, uploaded_deleted
