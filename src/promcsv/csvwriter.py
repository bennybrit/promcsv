"""CSV serialization and atomic per-cycle file writing.

Files are written to tmp/ as <final_name>.part, fsynced, then atomically
renamed into ready/ so readers never observe a partial CSV.
"""

from __future__ import annotations

import csv
import gzip
import io
import itertools
import math
import os
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from promcsv.config import CsvCfg
from promcsv.lifecycle import Dirs, make_filename, unique_dest

HEADER = ("timestamp", "metric", "type", "labels", "value")

_MAX_EXACT_INT = 2**53


def serialize_labels(labels: tuple[tuple[str, str], ...]) -> str:
    """Render label pairs as key=value;key=value, sorted by key.

    Values (only) are escaped: backslash first, then ";" and "=".
    """
    parts = []
    for key, value in sorted(labels, key=lambda kv: kv[0]):
        value = value.replace("\\", "\\\\").replace(";", "\\;").replace("=", "\\=")
        parts.append(f"{key}={value}")
    return ";".join(parts)


def format_value(v: float) -> str:
    """Render a sample value: NaN/+Inf/-Inf, bare integers, exact floats."""
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "+Inf" if v > 0 else "-Inf"
    if v == int(v) and abs(v) <= _MAX_EXACT_INT:
        return str(int(v))
    return repr(v)


def format_timestamp(dt: datetime, fmt: str) -> str:
    """Render an aware-UTC datetime as iso8601 (...Z) or integer epoch seconds."""
    if fmt == "epoch":
        return str(int(dt.timestamp()))
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_csv(
    samples: Iterable[Any],
    label: str,
    cycle_time: datetime,
    csv_cfg: CsvCfg,
    dirs: Dirs,
) -> Path | None:
    """Write one cycle's samples to ready/ atomically; return the final path.

    Zero samples: returns None and creates no file (not even in tmp/).
    On any exception the tmp .part file is removed, nothing appears in
    ready/, and the exception propagates.
    """
    it = iter(samples)
    try:
        first = next(it)
    except StopIteration:
        return None

    timestamp = format_timestamp(cycle_time, csv_cfg.timestamp_format)
    compress = csv_cfg.compress == "gzip"
    final_name = make_filename(label, cycle_time, compress=compress)
    part_path = dirs.tmp / f"{final_name}.part"

    def emit_rows(fh) -> None:
        writer = csv.writer(
            fh,
            delimiter=csv_cfg.delimiter,
            quoting=csv.QUOTE_MINIMAL,
            lineterminator="\n",
        )
        writer.writerow(HEADER)
        for s in itertools.chain((first,), it):
            writer.writerow(
                [timestamp, s.name, s.type, serialize_labels(s.labels), format_value(s.value)]
            )

    try:
        if compress:
            with open(part_path, "wb") as raw:
                # mtime=0: deterministic gzip header — identical samples yield identical bytes.
                with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                    with io.TextIOWrapper(gz, encoding="utf-8", newline="") as fh:
                        emit_rows(fh)
                # gzip trailer is flushed into `raw` by the GzipFile close above
                raw.flush()
                os.fsync(raw.fileno())
        else:
            with open(part_path, "w", encoding="utf-8", newline="") as fh:
                emit_rows(fh)
                fh.flush()
                os.fsync(fh.fileno())
        dest = unique_dest(dirs.ready, final_name)
        os.replace(part_path, dest)
        return dest
    finally:
        # No-op after a successful os.replace; removes the partial file on error.
        part_path.unlink(missing_ok=True)
