"""Tests for promcsv.csvwriter."""

from __future__ import annotations

import csv
import random
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pytest

from promcsv.config import CsvCfg
from promcsv.csvwriter import format_timestamp, format_value, serialize_labels, write_csv
from promcsv.lifecycle import ensure_dirs

Sample = namedtuple("Sample", "name type labels value")

CYCLE = datetime(2026, 7, 21, 10, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def dirs(tmp_path):
    return ensure_dirs(tmp_path / "out")


def cfg(delimiter: str = ",", timestamp_format: str = "iso8601", compress: str = "none") -> CsvCfg:
    return CsvCfg(delimiter=delimiter, timestamp_format=timestamp_format, compress=compress)


def read_rows(path: Path, delimiter: str) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh, delimiter=delimiter))


# --- label (de)serialization helpers used by the round-trip tests -----------


def _split_unescaped(s: str, sep: str) -> list[str]:
    """Split on sep, treating any backslash as an escape prefix (kept verbatim)."""
    parts: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            cur.append(s[i : i + 2])
            i += 2
        elif ch == sep:
            parts.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    parts.append("".join(cur))
    return parts


def _unescape(s: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "\\":
            out.append(s[i + 1])
            i += 2
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def deserialize_labels(s: str) -> tuple[tuple[str, str], ...]:
    """Inverse of serialize_labels (keys are never escaped, values are)."""
    if not s:
        return ()
    pairs = []
    for item in _split_unescaped(s, ";"):
        key, value = _split_unescaped(item, "=")
        pairs.append((key, _unescape(value)))
    return tuple(pairs)


# --- header ------------------------------------------------------------------


def test_header_exact_comma(dirs):
    path = write_csv([Sample("up", "gauge", (), 1.0)], "t", CYCLE, cfg(","), dirs)
    first_line = path.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "timestamp,metric,type,labels,value"


def test_header_exact_pipe(dirs):
    path = write_csv([Sample("up", "gauge", (), 1.0)], "t", CYCLE, cfg("|"), dirs)
    first_line = path.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "timestamp|metric|type|labels|value"


# --- serialize_labels ---------------------------------------------------------


def test_serialize_labels_sorted_by_key():
    assert serialize_labels((("z", "1"), ("a", "2"), ("m", "3"))) == "a=2;m=3;z=1"


def test_serialize_labels_empty():
    assert serialize_labels(()) == ""


def test_serialize_labels_escapes_semicolon():
    assert serialize_labels((("k", "a;b"),)) == r"k=a\;b"


def test_serialize_labels_escapes_equals():
    assert serialize_labels((("k", "a=b"),)) == r"k=a\=b"


def test_serialize_labels_escapes_backslash():
    assert serialize_labels((("k", "a\\b"),)) == r"k=a\\b"


def test_serialize_labels_escapes_backslash_before_specials():
    # value is a, \, ;, b: the backslash doubles first, then the ";" is escaped
    assert serialize_labels((("k", "a\\;b"),)) == r"k=a\\\;b"
    # value is \, =: -> \\ then \=
    assert serialize_labels((("k", "\\="),)) == r"k=\\\="


def test_serialize_labels_keys_untouched():
    # keys are never escaped, even if they contain special characters
    assert serialize_labels((("weird.key_name-1", "v"),)) == "weird.key_name-1=v"
    assert serialize_labels((("k;=", "v"),)) == "k;==v"


# --- fixed-seed fuzz round-trip -----------------------------------------------


def test_fuzz_label_values_roundtrip(dirs):
    rng = random.Random(42)
    alphabet = ["a", "b", "c", "X", "Y", ",", ";", "=", '"', "\\", "\n", "é", "日", " "]
    key_pool = ["alpha", "beta", "gamma", "delta", "epsilon"]

    samples = []
    for i in range(300):
        keys = rng.sample(key_pool, rng.randint(0, 4))
        labels = tuple(
            (key, "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))))
            for key in keys
        )
        samples.append(Sample(f"metric_{i}", "gauge", labels, float(i)))

    path = write_csv(samples, "fuzz", CYCLE, cfg(), dirs)
    rows = read_rows(path, ",")
    assert len(rows) == 301
    for sample, row in zip(samples, rows[1:]):
        assert deserialize_labels(row[3]) == tuple(sorted(sample.labels))


# --- format_value / format_timestamp ------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1.0, "1"),
        (15.0, "15"),
        (0.05, "0.05"),
        (1.581701187, "1.581701187"),
        (-3.0, "-3"),
        (float("inf"), "+Inf"),
        (float("-inf"), "-Inf"),
        (float("nan"), "NaN"),
    ],
)
def test_format_value(value, expected):
    assert format_value(value) == expected


def test_format_timestamp_iso8601_and_epoch():
    dt = datetime(2026, 7, 21, 10, 15, 0, tzinfo=timezone.utc)
    assert format_timestamp(dt, "iso8601") == "2026-07-21T10:15:00Z"
    assert int(dt.timestamp()) == 1784628900
    assert format_timestamp(dt, "epoch") == "1784628900"


def test_identical_timestamp_on_every_row(dirs):
    samples = [Sample(f"m{i}", "counter", (), float(i)) for i in range(5)]
    path = write_csv(samples, "t", CYCLE, cfg(timestamp_format="epoch"), dirs)
    rows = read_rows(path, ",")
    assert len(rows) == 6
    assert {row[0] for row in rows[1:]} == {"1784628900"}


# --- write_csv atomicity and lifecycle -----------------------------------------


def test_atomic_nothing_left_on_midwrite_failure(dirs, monkeypatch):
    real_writer = csv.writer

    class ExplodingWriter:
        def __init__(self, *args, **kwargs):
            self._real = real_writer(*args, **kwargs)
            self._rows = 0

        def writerow(self, row):
            self._rows += 1
            if self._rows == 3:  # header and first data row succeed, then boom
                raise OSError("disk full")
            self._real.writerow(row)

    monkeypatch.setattr(csv, "writer", ExplodingWriter)
    samples = [Sample("a", "gauge", (), 1.0), Sample("b", "gauge", (), 2.0)]
    with pytest.raises(OSError, match="disk full"):
        write_csv(samples, "t", CYCLE, cfg(), dirs)
    assert list(dirs.ready.iterdir()) == []
    assert list(dirs.tmp.iterdir()) == []


def test_zero_samples_returns_none_creates_nothing(dirs):
    assert write_csv([], "t", CYCLE, cfg(), dirs) is None
    assert write_csv(iter(()), "t", CYCLE, cfg(), dirs) is None
    assert list(dirs.ready.iterdir()) == []
    assert list(dirs.tmp.iterdir()) == []


def test_filename_exact_and_collision_suffixes(dirs):
    samples = [Sample("up", "gauge", (), 1.0)]
    p1 = write_csv(samples, "mme", CYCLE, cfg(), dirs)
    assert p1 == dirs.ready / "mme_20260721T101500Z.csv"
    assert p1.is_file()
    p2 = write_csv(samples, "mme", CYCLE, cfg(), dirs)
    assert p2 == dirs.ready / "mme_20260721T101500Z_1.csv"
    p3 = write_csv(samples, "mme", CYCLE, cfg(), dirs)
    assert p3 == dirs.ready / "mme_20260721T101500Z_2.csv"
    assert p1.is_file() and p2.is_file() and p3.is_file()
    assert list(dirs.tmp.iterdir()) == []


def test_label_value_with_delimiter_and_newline_roundtrips(dirs):
    labels = (("msg", "hello, world\nsecond line"),)
    path = write_csv([Sample("m", "gauge", labels, 1.0)], "t", CYCLE, cfg(","), dirs)
    rows = read_rows(path, ",")
    assert len(rows) == 2
    assert deserialize_labels(rows[1][3]) == labels
    assert rows[1][4] == "1"


# --- gzip-at-write (csv.compress: gzip) --------------------------------------


def test_gzip_roundtrip_equals_uncompressed(dirs):
    import gzip

    samples = [
        Sample("m1", "gauge", (), 1.0),
        Sample("m2", "counter", (("a", "x;y"), ("b", "z")), 2.5),
    ]
    plain = write_csv(samples, "plain", CYCLE, cfg(), dirs)
    gz = write_csv(samples, "gz", CYCLE, cfg(compress="gzip"), dirs)
    assert gz.name == "gz_20260721T101500Z.csv.gz"
    assert gzip.decompress(gz.read_bytes()).decode("utf-8") == plain.read_text(encoding="utf-8")


def test_gzip_deterministic_bytes(dirs):
    samples = [Sample("m1", "gauge", (), 1.0)]
    first = write_csv(samples, "a", CYCLE, cfg(compress="gzip"), dirs)
    second = write_csv(samples, "a", CYCLE, cfg(compress="gzip"), dirs)  # collision -> _1
    data = first.read_bytes()
    assert data[:2] == b"\x1f\x8b"  # gzip magic
    assert data[4:8] == b"\x00\x00\x00\x00"  # zeroed mtime header field
    assert data == second.read_bytes()  # identical samples -> identical bytes


def test_gzip_collision_suffix_before_full_extension(dirs):
    samples = [Sample("m1", "gauge", (), 1.0)]
    write_csv(samples, "mme", CYCLE, cfg(compress="gzip"), dirs)
    second = write_csv(samples, "mme", CYCLE, cfg(compress="gzip"), dirs)
    third = write_csv(samples, "mme", CYCLE, cfg(compress="gzip"), dirs)
    assert second.name == "mme_20260721T101500Z_1.csv.gz"
    assert third.name == "mme_20260721T101500Z_2.csv.gz"


def test_gzip_atomic_nothing_left_on_midwrite_failure(dirs, monkeypatch):
    import csv as csv_mod

    class ExplodingWriter:
        def __init__(self, *a, **k):
            pass

        def writerow(self, row):
            raise OSError("disk full")

    monkeypatch.setattr(csv_mod, "writer", ExplodingWriter)
    with pytest.raises(OSError):
        write_csv([Sample("m1", "gauge", (), 1.0)], "a", CYCLE, cfg(compress="gzip"), dirs)
    assert list(dirs.ready.iterdir()) == []
    assert list(dirs.tmp.iterdir()) == []


def test_gzip_zero_samples_returns_none(dirs):
    assert write_csv([], "a", CYCLE, cfg(compress="gzip"), dirs) is None
    assert list(dirs.ready.iterdir()) == []
    assert list(dirs.tmp.iterdir()) == []


def test_pipe_delimiter_with_pipe_in_label_value_roundtrips(dirs):
    samples = [Sample("m", "gauge", (("k", "a|b"),), 1.0)]
    path = write_csv(samples, "t", CYCLE, cfg("|"), dirs)
    rows = read_rows(path, "|")
    assert rows[1][3] == "k=a|b"  # quoted by the csv layer, intact after parsing
