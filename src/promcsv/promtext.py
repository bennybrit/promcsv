"""Prometheus text exposition format parser.

Pure single-pass parser: no I/O, no logging. Malformed sample lines are
skipped and counted; comment lines are never counted as malformed. Family
types come from ``# TYPE`` metadata, with child-suffix fallback (_bucket,
_sum, _count, _created) for histogram/summary/counter children.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple

_NAME_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL_NAME_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TYPES = frozenset({"counter", "gauge", "histogram", "summary", "untyped"})
_ESCAPES = {"\\": "\\", '"': '"', "n": "\n"}
_CHILD_SUFFIXES = ("_bucket", "_sum", "_count", "_created")


class Sample(NamedTuple):
    name: str
    type: str  # counter|gauge|histogram|summary|untyped
    labels: tuple[tuple[str, str], ...]  # exposition order preserved
    value: float


@dataclass
class ParseResult:
    samples: list[Sample]
    skipped: int  # malformed line count


def _parse_labels(line: str, i: int) -> tuple[tuple[tuple[str, str], ...], int] | None:
    """Parse a {name="value",...} block starting at line[i] == "{".

    Returns (labels, index past the closing brace), or None if malformed.
    """
    labels: list[tuple[str, str]] = []
    n = len(line)
    i += 1
    while True:
        if i < n and line[i] == "}":  # empty {} or trailing comma
            return tuple(labels), i + 1
        m = _LABEL_NAME_RE.match(line, i)
        if not m:
            return None
        label_name = m.group()
        i = m.end()
        if i >= n or line[i] != "=":
            return None
        i += 1
        if i >= n or line[i] != '"':
            return None
        i += 1
        buf: list[str] = []
        while i < n and line[i] != '"':
            ch = line[i]
            if ch == "\\" and i + 1 < n and line[i + 1] in _ESCAPES:
                buf.append(_ESCAPES[line[i + 1]])
                i += 2
                continue
            buf.append(ch)  # unknown escapes pass through as literal backslash
            i += 1
        if i >= n:  # unterminated quote
            return None
        i += 1
        labels.append((label_name, "".join(buf)))
        if i < n and line[i] == ",":
            i += 1
        elif i < n and line[i] == "}":
            return tuple(labels), i + 1
        else:
            return None


def _resolve_type(name: str, types: dict[str, str]) -> str:
    """Look up a sample's family type; exact TYPE metadata always wins."""
    if name in types:
        return types[name]
    for suffix in _CHILD_SUFFIXES:
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            if base in types:
                return types[base]
            if suffix == "_created" and base + "_total" in types:
                return types[base + "_total"]  # OpenMetrics counter child
    return "untyped"


def _parse_sample(line: str, types: dict[str, str]) -> Sample | None:
    m = _NAME_RE.match(line)
    if not m:
        return None
    name = m.group()
    i = m.end()
    labels: tuple[tuple[str, str], ...] = ()
    if i < len(line) and line[i] == "{":
        parsed = _parse_labels(line, i)
        if parsed is None:
            return None
        labels, i = parsed
    tokens = line[i:].split()
    if not tokens:  # missing value
        return None
    try:
        value = float(tokens[0])  # accepts Inf/NaN (any case) and exponents
    except ValueError:
        return None
    # Any further token is an exposition timestamp: ignored.
    return Sample(name=name, type=_resolve_type(name, types), labels=labels, value=value)


def parse_metrics(text: str) -> ParseResult:
    """Parse Prometheus exposition text into typed samples."""
    types: dict[str, str] = {}
    samples: list[Sample] = []
    skipped = 0
    for line in text.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.strip():
            continue
        if line.startswith("#"):
            parts = line.split()
            if len(parts) >= 4 and parts[0] == "#" and parts[1] == "TYPE":
                family_type = parts[3]
                types[parts[2]] = family_type if family_type in _TYPES else "untyped"
            continue  # HELP / EOF / other comments, malformed TYPE: skip silently
        sample = _parse_sample(line, types)
        if sample is None:
            skipped += 1
        else:
            samples.append(sample)
    return ParseResult(samples=samples, skipped=skipped)
