"""Prometheus text-format parser tests."""

from __future__ import annotations

import math

import pytest

from conftest import corpus
from promcsv.promtext import ParseResult, Sample, parse_metrics

CORPUS_NAMES = ["mme", "gtp-broker", "sgw-cp", "sgw-up", "pgw-cp", "pgw-up"]


def only_sample(text: str) -> Sample:
    result = parse_metrics(text)
    assert result.skipped == 0
    (sample,) = result.samples
    return sample


# --- names, labels, values ---


@pytest.mark.parametrize(
    "line,name,labels",
    [
        ("up 1", "up", ()),
        ('up{job="mme"} 1', "up", (("job", "mme"),)),
        (
            'm{a="1",b="2",c="3",d="4"} 1',
            "m",
            (("a", "1"), ("b", "2"), ("c", "3"), ("d", "4")),
        ),
        ("m{} 1", "m", ()),
        ('m{a="1",} 1', "m", (("a", "1"),)),
        ("name_with:colons 1", "name_with:colons", ()),
    ],
)
def test_names_and_labels(line, name, labels):
    assert only_sample(line) == Sample(name, "untyped", labels, 1.0)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (r"a\\b", "a\\b"),  # \\ -> backslash
        (r'a\"b', 'a"b'),  # \" -> quote
        (r"a\nb", "a\nb"),  # \n -> newline
        (r"a\tb", "a\\tb"),  # unknown escape passes through as backslash+t
        ("héllo → 世界", "héllo → 世界"),  # UTF-8 values
        ("x{y},=z", "x{y},=z"),  # structural chars fine inside quotes
    ],
)
def test_label_value_escapes(raw, expected):
    assert only_sample(f'm{{l="{raw}"}} 1').labels == (("l", expected),)


@pytest.mark.parametrize(
    "token,expected",
    [("42", 42.0), ("-7", -7.0), ("1e-05", 1e-05), ("1.5E3", 1500.0)],
)
def test_numeric_values(token, expected):
    assert only_sample(f"m {token}").value == expected


@pytest.mark.parametrize(
    "token,sign",
    [("+Inf", 1.0), ("Inf", 1.0), ("inf", 1.0), ("-Inf", -1.0), ("-INF", -1.0)],
)
def test_inf_values(token, sign):
    value = only_sample(f"m {token}").value
    assert math.isinf(value)
    assert math.copysign(1.0, value) == sign


@pytest.mark.parametrize("token", ["NaN", "nan", "NAN"])
def test_nan_values(token):
    assert math.isnan(only_sample(f"m {token}").value)


def test_timestamp_suffix_ignored():
    assert only_sample("metric 1 1712345678000") == Sample("metric", "untyped", (), 1.0)


# --- comments, blanks, line endings ---


def test_comments_and_blanks_skipped():
    text = "\n".join(
        [
            "# HELP foo Something helpful",
            "# TYPE foo counter",
            "",
            "   ",
            "# EOF",
            "# arbitrary comment",
            "#terse-comment",
            "# TYPE bar",  # malformed TYPE (too few tokens): silent skip
            "foo 1",
        ]
    )
    result = parse_metrics(text)
    assert result.skipped == 0
    assert result.samples == [Sample("foo", "counter", (), 1.0)]


def test_crlf_line_endings():
    result = parse_metrics('# TYPE m gauge\r\nm{a="b"} 2\r\n')
    assert result.skipped == 0
    assert result.samples == [Sample("m", "gauge", (("a", "b"),), 2.0)]


def test_empty_input():
    assert parse_metrics("") == ParseResult([], 0)


# --- TYPE metadata and child inheritance ---


@pytest.mark.parametrize("family", ["counter", "gauge", "histogram", "summary", "untyped"])
def test_all_types_recognized(family):
    assert only_sample(f"# TYPE m {family}\nm 1").type == family


def test_unknown_type_string_becomes_untyped():
    assert only_sample("# TYPE m stateset\nm 1").type == "untyped"


def test_sample_before_its_type_line_is_untyped():
    result = parse_metrics("m 1\n# TYPE m gauge\nm 2")
    assert [s.type for s in result.samples] == ["untyped", "gauge"]


def test_total_suffix_trusts_type_metadata():
    assert only_sample("# TYPE foo_total gauge\nfoo_total 1").type == "gauge"


def test_histogram_children_inherit():
    text = "\n".join(
        [
            "# TYPE lat histogram",
            'lat_bucket{le="0.1"} 1',
            'lat_bucket{le="+Inf"} 2',
            "lat_sum 0.3",
            "lat_count 2",
        ]
    )
    result = parse_metrics(text)
    assert result.skipped == 0
    assert [s.type for s in result.samples] == ["histogram"] * 4


def test_summary_children_inherit():
    text = "\n".join(
        [
            "# TYPE rpc summary",
            'rpc{quantile="0.5"} 0.1',
            'rpc{quantile="0.99"} 0.4',
            "rpc_sum 1.2",
            "rpc_count 9",
        ]
    )
    result = parse_metrics(text)
    assert result.skipped == 0
    assert [s.type for s in result.samples] == ["summary"] * 4


def test_created_inherits_from_counter():
    assert only_sample("# TYPE foo counter\nfoo_created 1.7e9").type == "counter"


def test_created_inherits_from_total_counter():
    assert only_sample("# TYPE foo_total counter\nfoo_created 1.7e9").type == "counter"


def test_exact_match_beats_suffix_strip():
    text = "# TYPE queue summary\n# TYPE queue_count gauge\nqueue_count 5"
    assert only_sample(text).type == "gauge"


def test_orphan_child_suffixes_are_untyped():
    result = parse_metrics("orphan_bucket 1\norphan_created 2")
    assert result.skipped == 0
    assert [s.type for s in result.samples] == ["untyped", "untyped"]


# --- malformed lines ---


@pytest.mark.parametrize(
    "bad",
    [
        "1metric 2",  # bad first char
        '{a="b"} 1',  # no metric name
        'm{a="unterminated 1',  # unterminated quote
        'm{a="\\',  # backslash then end of line
        "m",  # missing value
        'm{a="1"}',  # missing value after labels
        "m{",  # unclosed {
        'm{a="1"',  # missing }
        'm{1bad="x"} 1',  # bad label name
        "m{a} 1",  # missing =
        "m{a=1} 1",  # unquoted label value
        'm{a="1" b="2"} 1',  # missing separator between pairs
        "m notanumber",  # non-numeric value
    ],
)
def test_malformed_line_skipped_and_parsing_continues(bad):
    result = parse_metrics(bad + "\ngood 1")
    assert result.skipped == 1
    assert result.samples == [Sample("good", "untyped", (), 1.0)]


def test_all_garbage_never_raises():
    text = "!!!\n???\n= = =\n123 456\n%%%"
    result = parse_metrics(text)
    assert result.samples == []
    assert result.skipped == 5


# --- golden corpus ---


@pytest.mark.parametrize("name", CORPUS_NAMES)
def test_golden_corpus_parses_clean(name):
    text = corpus(name)
    result = parse_metrics(text)
    expected = sum(1 for line in text.splitlines() if line.strip() and not line.startswith("#"))
    assert result.skipped == 0
    assert len(result.samples) == expected


def test_mme_declares_cpu_seconds_total_as_gauge():
    samples = parse_metrics(corpus("mme")).samples
    cpu = [s for s in samples if s.name == "process_cpu_seconds_total"]
    assert cpu
    assert all(s.type == "gauge" for s in cpu)


def test_gtp_broker_buckets_are_histograms_with_le():
    samples = parse_metrics(corpus("gtp-broker")).samples
    buckets = [s for s in samples if s.name.endswith("_bucket")]
    assert buckets
    assert any(s.type == "histogram" and "le" in dict(s.labels) for s in buckets)
