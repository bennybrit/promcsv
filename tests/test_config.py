"""Config loading and validation tests."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from promcsv.config import ConfigError, load_config, parse_duration


@pytest.mark.parametrize(
    "text,expected",
    [
        ("10s", 10.0),
        ("5m", 300.0),
        ("2h", 7200.0),
        ("7d", 604800.0),
        ("1.5h", 5400.0),
        ("0.5s", 0.5),
    ],
)
def test_parse_duration_valid(text, expected):
    assert parse_duration(text, "f") == expected


@pytest.mark.parametrize("text", ["5", "5x", "-5s", "s5", "", "5 m", "m", "5sm", None, 5])
def test_parse_duration_invalid(text):
    with pytest.raises(ValueError) as e:
        parse_duration(text, "myfield")
    assert "myfield" in str(e.value)


def test_minimal_config_defaults(make_config, tmp_path):
    cfg = make_config()
    assert cfg.scrape_interval == 300.0
    assert cfg.scrape_timeout == 10.0
    assert cfg.retention == 604800.0
    assert cfg.output_dir == tmp_path / "out"
    assert cfg.log.level == "INFO"
    assert cfg.log.path is None
    assert cfg.csv.delimiter == ","
    assert cfg.csv.timestamp_format == "iso8601"
    assert cfg.filters.exclude == ()
    assert cfg.upload.target == "none"
    assert cfg.upload.s3 is None
    assert cfg.warnings == ()
    assert len(cfg.targets) == 1
    assert cfg.targets[0].label == "t1"


def test_full_config_round_trip(make_config):
    cfg = make_config(
        {
            "scrape_interval": "1m",
            "scrape_timeout": "5s",
            "retention": "2d",
            "output_dir": "/var/data/x",
            "log": {"level": "DEBUG", "path": "/var/log/x.log"},
            "csv": {"delimiter": "|", "timestamp_format": "epoch"},
            "metric_filters": {"exclude": ["^python_", "^process_"]},
            "targets": [
                {"label": "mme", "url": "http://127.0.0.10:39090/metrics"},
                {"label": "sgw-cp", "url": "https://127.0.0.13:39094/metrics"},
            ],
        }
    )
    assert cfg.scrape_interval == 60.0
    assert cfg.scrape_timeout == 5.0
    assert cfg.retention == 172800.0
    assert cfg.output_dir == Path("/var/data/x")
    assert cfg.log.level == "DEBUG"
    assert cfg.log.path == Path("/var/log/x.log")
    assert cfg.csv.delimiter == "|"
    assert cfg.csv.timestamp_format == "epoch"
    assert [p.pattern for p in cfg.filters.exclude] == ["^python_", "^process_"]
    assert [t.label for t in cfg.targets] == ["mme", "sgw-cp"]
    assert cfg.targets[1].url.startswith("https://")


def _errors(write_config, overrides=None, raw=None):
    with pytest.raises(ConfigError) as e:
        load_config(write_config(overrides, raw=raw))
    return e.value.errors


def test_unknown_key_top_level_did_you_mean(write_config):
    errors = _errors(write_config, {"scrape_intervall": "5m"})
    assert any("scrape_intervall: unknown key" in m and 'did you mean "scrape_interval"' in m for m in errors)


def test_unknown_key_nested(write_config):
    errors = _errors(write_config, {"log": {"levl": "INFO"}})
    assert any("log.levl: unknown key" in m and "level" in m for m in errors)


@pytest.mark.parametrize(
    "targets,fragment",
    [
        (None, "targets: required"),
        ([], "at least one target"),
        ("not-a-list", "expected a list"),
        ([{"url": "http://x/metrics"}], "targets[0].label: required"),
        ([{"label": "a"}], "targets[0].url: required"),
        ([{"label": "bad label!", "url": "http://x/m"}], "targets[0].label: invalid label"),
        ([{"label": "a", "url": "ftp://x/m"}], "targets[0].url: invalid URL"),
        ([{"label": "a", "url": "127.0.0.1:9/m"}], "targets[0].url: invalid URL"),
        (
            [{"label": "a", "url": "http://x/m"}, {"label": "a", "url": "http://y/m"}],
            "targets[1].label: duplicate",
        ),
    ],
)
def test_target_validation(write_config, targets, fragment):
    errors = _errors(write_config, {"targets": targets})
    assert any(fragment in m for m in errors), errors


def test_timeout_must_be_less_than_interval(write_config):
    errors = _errors(write_config, {"scrape_interval": "10s", "scrape_timeout": "10s"})
    assert any("scrape_timeout: must be smaller than scrape_interval" in m for m in errors)


def test_interval_floor(write_config):
    errors = _errors(write_config, {"scrape_interval": "0.5s", "scrape_timeout": "0.1s"})
    assert any("scrape_interval: must be at least 1s" in m for m in errors)


def test_retention_below_interval_is_warning_not_error(make_config):
    cfg = make_config({"scrape_interval": "5m", "retention": "1m"})
    assert any("retention" in w for w in cfg.warnings)


@pytest.mark.parametrize("delim", ["ab", '"', "\n", ""])
def test_bad_delimiter(write_config, delim):
    errors = _errors(write_config, {"csv": {"delimiter": delim}})
    assert any("csv.delimiter" in m for m in errors)


@pytest.mark.parametrize(
    "overrides,fragment",
    [
        ({"csv": {"timestamp_format": "unix"}}, "csv.timestamp_format: must be one of"),
        ({"log": {"level": "TRACE"}}, "log.level: must be one of"),
        ({"upload": {"target": "ftp"}}, "upload.target: must be one of"),
    ],
)
def test_bad_enums(write_config, overrides, fragment):
    errors = _errors(write_config, overrides)
    assert any(fragment in m for m in errors), errors


def test_bad_exclude_regex_message(write_config):
    errors = _errors(write_config, {"metric_filters": {"exclude": ["valid", "(unclosed"]}})
    assert any("metric_filters.exclude[1]: invalid regex" in m for m in errors)


def test_exclude_not_a_list(write_config):
    errors = _errors(write_config, {"metric_filters": {"exclude": "^python_"}})
    assert any("metric_filters.exclude: expected a list" in m for m in errors)


def test_filters_keep_semantics(make_config):
    cfg = make_config({"metric_filters": {"exclude": ["^process_", "_bucket$"]}})
    keep = cfg.filters.keep
    assert keep("mme_session")
    assert not keep("process_cpu_seconds_total")
    assert keep("some_process_metric")  # ^ anchor respected (re.search)
    assert not keep("foo_bucket")
    assert keep("foo_bucket_total")


S3_BASE = {"upload": {"target": "s3", "s3": {"bucket": "b", "region": "r"}}}


def test_s3_requires_section(write_config):
    errors = _errors(write_config, {"upload": {"target": "s3"}})
    assert any('upload.s3: required when upload.target is "s3"' in m for m in errors)


def test_s3_requires_bucket(write_config):
    errors = _errors(write_config, {"upload": {"target": "s3", "s3": {"region": "r"}}})
    assert any("upload.s3.bucket: required" in m for m in errors)


def test_s3_region_required_without_endpoint(write_config):
    errors = _errors(write_config, {"upload": {"target": "s3", "s3": {"bucket": "b"}}})
    assert any("upload.s3.region: required" in m for m in errors)


def test_s3_endpoint_url_waives_region(make_config, monkeypatch):
    _pretend_boto3(monkeypatch)
    cfg = make_config(
        {"upload": {"target": "s3", "s3": {"bucket": "b", "endpoint_url": "http://minio:9000"}}}
    )
    assert cfg.upload.s3.region is None
    assert cfg.upload.s3.endpoint_url == "http://minio:9000"


@pytest.mark.parametrize("prefix,expected", [("a", "a/"), ("a/", "a/"), ("", ""), ("x/y", "x/y/")])
def test_s3_prefix_normalization(make_config, monkeypatch, prefix, expected):
    _pretend_boto3(monkeypatch)
    cfg = make_config(
        {"upload": {"target": "s3", "s3": {"bucket": "b", "region": "r", "prefix": prefix}}}
    )
    assert cfg.upload.s3.prefix == expected


def test_s3_sse_enum(write_config):
    errors = _errors(
        write_config,
        {"upload": {"target": "s3", "s3": {"bucket": "b", "region": "r", "sse": "kms"}}},
    )
    assert any("upload.s3.sse: must be one of AES256, aws:kms" in m for m in errors)


def test_s3_kms_key_requires_sse_kms(write_config):
    errors = _errors(
        write_config,
        {"upload": {"target": "s3", "s3": {"bucket": "b", "region": "r", "kms_key_id": "k"}}},
    )
    assert any("upload.s3.kms_key_id: requires sse: aws:kms" in m for m in errors)


def test_s3_sse_kms_with_key_ok(make_config, monkeypatch):
    _pretend_boto3(monkeypatch)
    cfg = make_config(
        {
            "upload": {
                "target": "s3",
                "s3": {
                    "bucket": "b",
                    "region": "r",
                    "sse": "aws:kms",
                    "kms_key_id": "arn:aws:kms:x",
                    "storage_class": "STANDARD_IA",
                },
            }
        }
    )
    assert cfg.upload.s3.sse == "aws:kms"
    assert cfg.upload.s3.kms_key_id == "arn:aws:kms:x"
    assert cfg.upload.s3.storage_class == "STANDARD_IA"


def test_s3_boto3_missing_hint(write_config, monkeypatch):
    import importlib.util

    real = importlib.util.find_spec

    def fake_find_spec(name, *a, **k):
        if name == "boto3":
            return None
        return real(name, *a, **k)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    errors = _errors(write_config, S3_BASE)
    assert any("boto3 is not installed" in m and "pip install" in m for m in errors)


def _pretend_boto3(monkeypatch):
    """Make find_spec('boto3') succeed regardless of the host (boto3 may be absent here)."""
    import importlib.util

    real = importlib.util.find_spec

    def fake_find_spec(name, *a, **k):
        if name == "boto3":
            return object()
        return real(name, *a, **k)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)


def test_multiple_errors_accumulate(write_config):
    errors = _errors(
        write_config,
        {
            "scrape_interval": "bogus",
            "csv": {"delimiter": "||"},
            "log": {"level": "NOPE"},
            "targets": [{"label": "a", "url": "no-scheme"}],
        },
    )
    assert len(errors) >= 4


def test_file_not_found(tmp_path):
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path / "nope.yaml")
    assert "not found" in str(e.value)


def test_invalid_yaml_syntax(write_config):
    errors = _errors(write_config, raw="targets: [{label: 'a'\n  broken")
    assert any("invalid YAML" in m for m in errors)


def test_empty_file(write_config):
    errors = _errors(write_config, raw="")
    assert any("empty" in m for m in errors)


def test_top_level_not_mapping(write_config):
    errors = _errors(write_config, raw="- just\n- a list\n")
    assert any("must be a mapping" in m for m in errors)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permission bits")
def test_permission_denied(write_config):
    path = write_config()
    path.chmod(0o000)
    try:
        with pytest.raises(ConfigError) as e:
            load_config(path)
        assert "cannot read" in str(e.value)
    finally:
        path.chmod(0o644)


def test_unknown_key_without_close_match_has_no_hint(write_config):
    errors = _errors(write_config, {"zzz_bogus_zzz": 1})
    msg = next(m for m in errors if "zzz_bogus_zzz" in m)
    assert "unknown key" in msg and "did you mean" not in msg


def test_section_not_a_mapping(write_config):
    errors = _errors(write_config, {"log": "not-a-mapping"})
    assert any("log: expected a mapping" in m for m in errors)


def test_string_field_wrong_type(write_config):
    errors = _errors(write_config, {"output_dir": 123})
    assert any("output_dir: expected a string, got int" in m for m in errors)


def test_target_entry_not_a_mapping(write_config):
    errors = _errors(write_config, {"targets": ["just-a-string"]})
    assert any("targets[0]: expected a mapping" in m for m in errors)


def test_config_path_is_directory(tmp_path):
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path)  # IsADirectoryError -> OSError branch
    assert "cannot read" in str(e.value)


def test_exclude_null_treated_as_empty(make_config):
    cfg = make_config({"metric_filters": {"exclude": None}})
    assert cfg.filters.exclude == ()


def test_exclude_entry_not_a_string(write_config):
    errors = _errors(write_config, {"metric_filters": {"exclude": [123]}})
    assert any("metric_filters.exclude[0]: expected a regex string" in m for m in errors)


def test_s3_section_validated_even_when_target_none(write_config, make_config, monkeypatch):
    # shape errors surface early so a later switch to target: s3 just works
    errors = _errors(
        write_config,
        {"upload": {"target": "none", "s3": {"bucket": "b", "region": "r", "buckett": "x"}}},
    )
    assert any("upload.s3.buckett: unknown key" in m for m in errors)
    cfg = make_config({"upload": {"target": "none", "s3": {"bucket": "b", "region": "r"}}})
    assert cfg.upload.target == "none" and cfg.upload.s3 is None  # parsed but unused
    cfg = make_config({"upload": {"target": "none", "s3": "junk"}})  # non-mapping, unused: ignored
    assert cfg.upload.s3 is None


def test_config_is_frozen(make_config):
    cfg = make_config()
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.scrape_interval = 1.0
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.targets[0].label = "x"


# --- csv.compress (v1.1) --------------------------------------------------------


@pytest.mark.parametrize("value,expected", [(None, "none"), ("none", "none"), ("gzip", "gzip")])
def test_compress_valid(make_config, value, expected):
    overrides = {} if value is None else {"csv": {"compress": value}}
    assert make_config(overrides).csv.compress == expected


def test_compress_invalid(write_config):
    errors = _errors(write_config, {"csv": {"compress": "zstd"}})
    assert any("csv.compress: must be one of none, gzip" in m for m in errors)


# --- upload.sftp (v1.1) ----------------------------------------------------------


def _pretend_paramiko(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec

    def fake_find_spec(name, *a, **k):
        return object() if name == "paramiko" else real(name, *a, **k)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)


SFTP_MIN = {
    "host": "sftp.example.com",
    "username": "metrics",
    "remote_dir": "/upload/mc",
    "known_hosts": "/etc/promcsv/known_hosts",
}


def _sftp_overrides(**extra):
    return {"upload": {"target": "sftp", "sftp": {**SFTP_MIN, **extra}}}


def test_sftp_full_round_trip(make_config, monkeypatch):
    _pretend_paramiko(monkeypatch)
    cfg = make_config(_sftp_overrides(port=2222, key_file="/etc/promcsv/sftp_key"))
    sftp = cfg.upload.sftp
    assert cfg.upload.target == "sftp"
    assert sftp.host == "sftp.example.com"
    assert sftp.port == 2222
    assert sftp.username == "metrics"
    assert sftp.key_file == Path("/etc/promcsv/sftp_key")
    assert sftp.remote_dir == "/upload/mc"
    assert sftp.known_hosts == Path("/etc/promcsv/known_hosts")


def test_sftp_defaults(make_config, monkeypatch):
    _pretend_paramiko(monkeypatch)
    cfg = make_config(_sftp_overrides())
    assert cfg.upload.sftp.port == 22
    assert cfg.upload.sftp.key_file is None


def test_sftp_section_required(write_config, monkeypatch):
    _pretend_paramiko(monkeypatch)
    errors = _errors(write_config, {"upload": {"target": "sftp"}})
    assert any('upload.sftp: required when upload.target is "sftp"' in m for m in errors)


@pytest.mark.parametrize("field", ["host", "username", "remote_dir", "known_hosts"])
def test_sftp_required_fields(write_config, monkeypatch, field):
    _pretend_paramiko(monkeypatch)
    section = {k: v for k, v in SFTP_MIN.items() if k != field}
    errors = _errors(write_config, {"upload": {"target": "sftp", "sftp": section}})
    assert any(f"upload.sftp.{field}: required" in m for m in errors)


@pytest.mark.parametrize(
    "port,fragment",
    [
        ("22", "expected an integer, got str"),
        (True, "expected an integer, got bool"),
        (0, "must be between 1 and 65535"),
        (65536, "must be between 1 and 65535"),
    ],
)
def test_sftp_port_validation(write_config, monkeypatch, port, fragment):
    _pretend_paramiko(monkeypatch)
    errors = _errors(write_config, _sftp_overrides(port=port))
    assert any(f"upload.sftp.port: {fragment}" in m for m in errors), errors


def test_sftp_unknown_key_did_you_mean(write_config, monkeypatch):
    _pretend_paramiko(monkeypatch)
    errors = _errors(write_config, _sftp_overrides(usernme="x"))
    assert any('upload.sftp.usernme: unknown key (did you mean "username"?)' in m for m in errors)


@pytest.mark.parametrize(
    "remote_dir,expected", [("/up/mc/", "/up/mc"), ("/up/mc", "/up/mc"), ("/", "/"), ("rel/", "rel")]
)
def test_sftp_remote_dir_trailing_slash(make_config, monkeypatch, remote_dir, expected):
    _pretend_paramiko(monkeypatch)
    cfg = make_config(_sftp_overrides(remote_dir=remote_dir))
    assert cfg.upload.sftp.remote_dir == expected


def test_sftp_paramiko_missing_hint_live(write_config):
    # paramiko is genuinely not installed on this host
    errors = _errors(write_config, _sftp_overrides())
    assert any("paramiko is not installed" in m and "pip install" in m for m in errors)


def test_sftp_section_validated_even_when_target_none(write_config, make_config):
    errors = _errors(
        write_config,
        {"upload": {"target": "none", "sftp": {**SFTP_MIN, "hostt": "x"}}},
    )
    assert any("upload.sftp.hostt: unknown key" in m for m in errors)
    cfg = make_config({"upload": {"target": "none", "sftp": SFTP_MIN}})
    assert cfg.upload.target == "none" and cfg.upload.sftp is None  # parsed but unused
    cfg = make_config({"upload": {"target": "none", "sftp": "junk"}})  # non-mapping: ignored
    assert cfg.upload.sftp is None


# --- upload.layout (v1.2) --------------------------------------------------------


@pytest.mark.parametrize("value,expected", [(None, "flat"), ("flat", "flat"), ("per-target", "per-target")])
def test_layout_valid(make_config, value, expected):
    overrides = {} if value is None else {"upload": {"layout": value}}
    assert make_config(overrides).upload.layout == expected


def test_layout_invalid(write_config):
    errors = _errors(write_config, {"upload": {"layout": "nested"}})
    assert any("upload.layout: must be one of flat, per-target" in m for m in errors)


def test_layout_accepted_with_target_none(make_config):
    cfg = make_config({"upload": {"target": "none", "layout": "per-target"}})
    assert cfg.upload.target == "none" and cfg.upload.layout == "per-target"  # parsed, unused


# --- QA gap-fill: shape errors and permitted duplicates ---------------------


def test_target_entry_not_a_mapping(write_config):
    errors = _errors(write_config, {"targets": ["just-a-string"]})
    assert any("targets[0]" in m and "mapping" in m for m in errors)


@pytest.mark.parametrize("section", ["log", "csv", "metric_filters", "upload"])
def test_section_not_a_mapping(write_config, section):
    errors = _errors(write_config, {section: "bogus"})
    assert any(f"{section}: expected a mapping" in m for m in errors)


def test_duplicate_urls_with_different_labels_allowed(make_config):
    # deliberate: scraping one endpoint under two names is legitimate
    cfg = make_config(
        {
            "targets": [
                {"label": "a", "url": "http://127.0.0.1:9100/metrics"},
                {"label": "b", "url": "http://127.0.0.1:9100/metrics"},
            ]
        }
    )
    assert [t.label for t in cfg.targets] == ["a", "b"]
