"""Tests for promcsv.lifecycle."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from promcsv.lifecycle import (
    LockHeldError,
    SingleInstanceLock,
    ensure_dirs,
    list_csvs,
    make_filename,
    mark_uploaded,
    parse_filename,
    sweep_retention,
    unique_dest,
)

SRC = str(Path(__file__).resolve().parents[1] / "src")

NOW = 1_784_628_900.0
RETENTION = 3600.0


# --- ensure_dirs ---------------------------------------------------------------


def test_ensure_dirs_creates_subdirs(tmp_path):
    dirs = ensure_dirs(tmp_path / "out")
    assert dirs.root == tmp_path / "out"
    assert dirs.tmp == tmp_path / "out" / "tmp"
    assert dirs.ready == tmp_path / "out" / "ready"
    assert dirs.uploaded == tmp_path / "out" / "uploaded"
    for sub in (dirs.tmp, dirs.ready, dirs.uploaded):
        assert sub.is_dir()


def test_ensure_dirs_idempotent_and_purges_only_tmp_part_files(tmp_path):
    dirs = ensure_dirs(tmp_path / "out")
    stale = dirs.tmp / "mme_20260721T101500Z.csv.part"
    stale.write_text("partial")
    other = dirs.tmp / "other.txt"
    other.write_text("keep")
    ready_part = dirs.ready / "x.part"
    ready_part.write_text("keep")

    assert ensure_dirs(tmp_path / "out") == dirs  # idempotent
    assert not stale.exists()  # stale partial purged
    assert other.exists()  # non-.part in tmp survives
    assert ready_part.exists()  # .part outside tmp untouched


# --- SingleInstanceLock ----------------------------------------------------------


def _try_lock_in_subprocess(output_dir: Path) -> subprocess.CompletedProcess:
    """Attempt to take the lock from a separate process (flock is per-fd in-process)."""
    code = "\n".join(
        [
            "import sys",
            f"sys.path.insert(0, {SRC!r})",
            "from pathlib import Path",
            "from promcsv.lifecycle import SingleInstanceLock, LockHeldError",
            "try:",
            f"    with SingleInstanceLock(Path({str(output_dir)!r})):",
            "        print('acquired')",
            "except LockHeldError as e:",
            "    print(e)",
            "    sys.exit(3)",
        ]
    )
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )


def test_lock_blocks_second_process_then_releases_on_clean_exit(tmp_path):
    out = tmp_path / "deep" / "out"  # also exercises parents=True
    with SingleInstanceLock(out):
        assert out.is_dir()
        res = _try_lock_in_subprocess(out)
        assert res.returncode == 3
        assert "another promcsv instance is using this output_dir" in res.stdout
        assert "point -c at a config with a different output_dir" in res.stdout
    assert (out / ".lock").exists()  # the lock file itself is never deleted
    res = _try_lock_in_subprocess(out)
    assert res.returncode == 0
    assert res.stdout.strip() == "acquired"


def test_lock_held_error_message_and_fd_closed(tmp_path, monkeypatch):
    """Unit-level check of the failure path: flock denied -> LockHeldError, fd closed."""
    import fcntl

    closed = []
    real_close = os.close

    def flock_denied(fd, op):
        raise OSError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(fcntl, "flock", flock_denied)
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), real_close(fd)))
    with pytest.raises(LockHeldError) as excinfo:
        SingleInstanceLock(tmp_path / "out").__enter__()
    assert (
        str(excinfo.value)
        == "another promcsv instance is using this output_dir; "
        "stop it or point -c at a config with a different output_dir"
    )
    assert len(closed) == 1  # the fd was not leaked


def test_lock_released_after_exception_in_with_block(tmp_path):
    out = tmp_path / "out"
    with pytest.raises(RuntimeError, match="boom"):
        with SingleInstanceLock(out):
            raise RuntimeError("boom")
    res = _try_lock_in_subprocess(out)
    assert res.returncode == 0
    assert res.stdout.strip() == "acquired"


# --- filenames -------------------------------------------------------------------


def test_make_filename():
    dt = datetime(2026, 7, 21, 10, 15, 0, tzinfo=timezone.utc)
    assert make_filename("mme", dt) == "mme_20260721T101500Z.csv"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("mme_20260721T101500Z.csv", "mme"),
        ("sgw_cp_20260721T101500Z_1.csv", "sgw_cp"),
        ("garbage.csv", None),
        ("mme_20260721T101500Z.txt", None),
    ],
)
def test_parse_filename(name, expected):
    assert parse_filename(name) == expected


def test_unique_dest_sequence(tmp_path):
    name = "mme_20260721T101500Z.csv"
    assert unique_dest(tmp_path, name) == tmp_path / name
    (tmp_path / name).write_text("")
    assert unique_dest(tmp_path, name) == tmp_path / "mme_20260721T101500Z_1.csv"
    (tmp_path / "mme_20260721T101500Z_1.csv").write_text("")
    assert unique_dest(tmp_path, name) == tmp_path / "mme_20260721T101500Z_2.csv"


def test_mark_uploaded_moves_and_handles_collision(tmp_path):
    dirs = ensure_dirs(tmp_path / "out")
    name = "mme_20260721T101500Z.csv"
    first = dirs.ready / name
    first.write_text("one")
    moved = mark_uploaded(first, dirs)
    assert moved == dirs.uploaded / name  # name preserved
    assert moved.read_text() == "one"
    assert not first.exists()

    second = dirs.ready / name
    second.write_text("two")
    moved2 = mark_uploaded(second, dirs)
    assert moved2 == dirs.uploaded / "mme_20260721T101500Z_1.csv"
    assert moved2.read_text() == "two"
    assert not second.exists()


# --- sweep_retention ----------------------------------------------------------------


def _aged_file(path: Path, mtime: float) -> Path:
    path.write_text("x")
    os.utime(path, (mtime, mtime))
    return path


def test_sweep_deletes_strictly_older_keeps_boundary_and_young(tmp_path, caplog):
    dirs = ensure_dirs(tmp_path / "out")
    old_ready_1 = _aged_file(dirs.ready / "a_20260721T000000Z.csv", NOW - RETENTION - 1)
    old_ready_2 = _aged_file(dirs.ready / "b_20260721T000000Z.csv", NOW - RETENTION - 100)
    boundary = _aged_file(dirs.ready / "c_20260721T000000Z.csv", NOW - RETENTION)
    young = _aged_file(dirs.ready / "d_20260721T000000Z.csv", NOW - 10)
    ready_txt = _aged_file(dirs.ready / "notes.txt", NOW - 999_999)
    old_uploaded = _aged_file(dirs.uploaded / "e_20260721T000000Z.csv", NOW - RETENTION - 5)
    young_uploaded = _aged_file(dirs.uploaded / "f_20260721T000000Z.csv", NOW - 1)
    uploaded_part = _aged_file(dirs.uploaded / "g.part", NOW - 999_999)

    caplog.set_level(logging.INFO, logger="promcsv.lifecycle")
    counts = sweep_retention(dirs, RETENTION, NOW, uploader_configured=True)

    assert counts == (2, 1)
    assert not old_ready_1.exists()
    assert not old_ready_2.exists()
    assert boundary.exists()  # mtime == now - retention: strictly older only
    assert young.exists()
    assert ready_txt.exists()  # only *.csv is ever touched
    assert not old_uploaded.exists()
    assert young_uploaded.exists()
    assert uploaded_part.exists()

    records = [r for r in caplog.records if r.name == "promcsv.lifecycle"]
    assert len(records) == 2
    by_level = {r.levelname: r.getMessage() for r in records}
    assert "2" in by_level["WARNING"]  # ready/ deletions with an uploader configured
    assert "1" in by_level["INFO"]  # uploaded/ deletions


def test_sweep_ready_deletions_are_info_without_uploader(tmp_path, caplog):
    dirs = ensure_dirs(tmp_path / "out")
    _aged_file(dirs.ready / "a_20260721T000000Z.csv", NOW - RETENTION - 1)

    caplog.set_level(logging.INFO, logger="promcsv.lifecycle")
    counts = sweep_retention(dirs, RETENTION, NOW, uploader_configured=False)

    assert counts == (1, 0)
    records = [r for r in caplog.records if r.name == "promcsv.lifecycle"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "1" in records[0].getMessage()


def test_sweep_no_deletions_no_log_lines(tmp_path, caplog):
    dirs = ensure_dirs(tmp_path / "out")
    _aged_file(dirs.ready / "a_20260721T000000Z.csv", NOW - 10)
    _aged_file(dirs.uploaded / "b_20260721T000000Z.csv", NOW - 10)

    caplog.set_level(logging.DEBUG, logger="promcsv.lifecycle")
    assert sweep_retention(dirs, RETENTION, NOW, uploader_configured=True) == (0, 0)
    assert [r for r in caplog.records if r.name == "promcsv.lifecycle"] == []


def test_sweep_tolerates_file_vanishing_mid_sweep(tmp_path, monkeypatch):
    dirs = ensure_dirs(tmp_path / "out")
    _aged_file(dirs.ready / "a_20260721T000000Z.csv", NOW - RETENTION - 1)
    _aged_file(dirs.ready / "b_20260721T000000Z.csv", NOW - RETENTION - 1)

    real_unlink = Path.unlink
    state = {"raised": False}

    def flaky_unlink(self, *args, **kwargs):
        if not state["raised"]:
            state["raised"] = True
            raise FileNotFoundError(str(self))  # simulate a concurrent deletion
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    counts = sweep_retention(dirs, RETENTION, NOW, uploader_configured=False)

    assert counts == (1, 0)  # the vanished file is skipped, not counted
    assert len(list(dirs.ready.glob("*.csv"))) == 1  # the "vanished" one is still there


# --- .csv.gz support (v1.1) ---------------------------------------------------


def test_make_filename_compressed():
    ts = datetime(2026, 7, 21, 10, 15, 0, tzinfo=timezone.utc)
    assert make_filename("mme", ts, compress=True) == "mme_20260721T101500Z.csv.gz"
    assert make_filename("mme", ts, compress=False) == "mme_20260721T101500Z.csv"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("mme_20260721T101500Z.csv.gz", "mme"),
        ("sgw_cp_20260721T101500Z_1.csv.gz", "sgw_cp"),
        ("mme_20260721T101500Z.gz", None),  # bare .gz is not a cycle file
        ("mme_20260721T101500Z.csv.gz.part", None),
    ],
)
def test_parse_filename_gz(name, expected):
    assert parse_filename(name) == expected


def test_unique_dest_gz_suffix_before_full_extension(tmp_path):
    name = "mme_20260721T101500Z.csv.gz"
    first = unique_dest(tmp_path, name)
    assert first == tmp_path / name
    first.touch()
    second = unique_dest(tmp_path, name)
    assert second == tmp_path / "mme_20260721T101500Z_1.csv.gz"
    second.touch()
    assert unique_dest(tmp_path, name) == tmp_path / "mme_20260721T101500Z_2.csv.gz"


def test_mark_uploaded_gz_collision(tmp_path):
    dirs = ensure_dirs(tmp_path / "out")
    name = "a_20260101T000000Z.csv.gz"
    (dirs.uploaded / name).write_bytes(b"old")
    src = dirs.ready / name
    src.write_bytes(b"new")
    dest = mark_uploaded(src, dirs)
    assert dest == dirs.uploaded / "a_20260101T000000Z_1.csv.gz"
    assert not src.exists()


def test_list_csvs_mixed_extensions_sorted(tmp_path):
    (tmp_path / "b_20260101T000500Z.csv.gz").touch()
    (tmp_path / "a_20260101T000000Z.csv").touch()
    (tmp_path / "notes.txt").touch()
    (tmp_path / "x.part").touch()
    names = [p.name for p in list_csvs(tmp_path)]
    assert names == ["a_20260101T000000Z.csv", "b_20260101T000500Z.csv.gz"]


def test_sweep_mixed_extensions(tmp_path, caplog):
    dirs = ensure_dirs(tmp_path / "out")
    now = 1_000_000.0
    retention = 100.0
    old_csv = _aged_file(dirs.ready / "a_20260101T000000Z.csv", now - 200)
    old_gz = _aged_file(dirs.ready / "b_20260101T000000Z.csv.gz", now - 200)
    young_gz = _aged_file(dirs.ready / "c_20260101T000000Z.csv.gz", now - 50)
    other = _aged_file(dirs.ready / "keep.txt", now - 200)
    with caplog.at_level(logging.INFO):
        ready_deleted, uploaded_deleted = sweep_retention(dirs, retention, now, False)
    assert ready_deleted == 2 and uploaded_deleted == 0
    assert not old_csv.exists() and not old_gz.exists()
    assert young_gz.exists() and other.exists()
