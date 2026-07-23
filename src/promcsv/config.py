"""Configuration loading and validation.

All validation errors are accumulated and reported together, each prefixed
with its field path. Unknown keys are rejected (with a did-you-mean hint) so
typos fail fast instead of silently applying defaults.
"""

from __future__ import annotations

import difflib
import importlib.util
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
TIMESTAMP_FORMATS = ("iso8601", "epoch")
UPLOAD_TARGETS = ("none", "s3", "sftp")
SSE_VALUES = ("AES256", "aws:kms")
COMPRESS_VALUES = ("none", "gzip")
LAYOUT_VALUES = ("flat", "per-target")
SFTP_ENV_PASSWORD = "PROMCSV_SFTP_PASSWORD"


class ConfigError(Exception):
    """One or more configuration problems; str(e) lists all of them."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


def parse_duration(text: Any, field: str) -> float:
    """Parse a duration string like 10s / 5m / 2h / 7d into seconds."""
    if not isinstance(text, str):
        raise ValueError(f"{field}: expected a duration string like \"5m\", got {text!r}")
    m = _DURATION_RE.match(text)
    if not m:
        raise ValueError(
            f"{field}: invalid duration {text!r} (expected <number><s|m|h|d>, e.g. \"30s\", \"5m\")"
        )
    return float(m.group(1)) * _DURATION_UNITS[m.group(2)]


@dataclass(frozen=True)
class Target:
    label: str
    url: str


@dataclass(frozen=True)
class CsvCfg:
    delimiter: str
    timestamp_format: str
    compress: str = "none"


@dataclass(frozen=True)
class LogCfg:
    level: str
    path: Path | None


@dataclass(frozen=True)
class Filters:
    exclude: tuple[re.Pattern, ...]

    def keep(self, metric_name: str) -> bool:
        return not any(p.search(metric_name) for p in self.exclude)


@dataclass(frozen=True)
class S3Cfg:
    bucket: str
    prefix: str
    region: str | None
    endpoint_url: str | None
    sse: str | None
    kms_key_id: str | None
    storage_class: str | None


@dataclass(frozen=True)
class SftpCfg:
    host: str
    port: int
    username: str
    key_file: Path | None
    remote_dir: str
    known_hosts: Path


@dataclass(frozen=True)
class UploadCfg:
    target: str
    s3: S3Cfg | None
    sftp: SftpCfg | None = None
    layout: str = "flat"  # flat: all files under prefix/remote_dir; per-target: one subdir per label


@dataclass(frozen=True)
class Config:
    scrape_interval: float
    scrape_timeout: float
    retention: float
    output_dir: Path
    log: LogCfg
    csv: CsvCfg
    filters: Filters
    targets: tuple[Target, ...]
    upload: UploadCfg
    warnings: tuple[str, ...]


class _Validator:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def check_keys(self, d: dict, allowed: set[str], path: str) -> None:
        for key in d:
            if key not in allowed:
                hint = ""
                close = difflib.get_close_matches(str(key), allowed, n=1)
                if close:
                    hint = f' (did you mean "{close[0]}"?)'
                self.error(f"{path}{key}: unknown key{hint}")

    def section(self, parent: dict, key: str, path: str) -> dict:
        val = parent.get(key)
        if val is None:
            return {}
        if not isinstance(val, dict):
            self.error(f"{path}{key}: expected a mapping")
            return {}
        return val

    def string(self, d: dict, key: str, path: str, default: Any = None, required: bool = False) -> Any:
        if key not in d or d[key] is None:
            if required:
                self.error(f"{path}{key}: required")
            return default
        val = d[key]
        if not isinstance(val, str):
            self.error(f"{path}{key}: expected a string, got {type(val).__name__}")
            return default
        return val

    def integer(self, d: dict, key: str, path: str, default: int, lo: int, hi: int) -> int:
        if key not in d or d[key] is None:
            return default
        val = d[key]
        if not isinstance(val, int) or isinstance(val, bool):
            self.error(f"{path}{key}: expected an integer, got {type(val).__name__}")
            return default
        if not (lo <= val <= hi):
            self.error(f"{path}{key}: must be between {lo} and {hi} (got {val})")
            return default
        return val

    def enum(self, d: dict, key: str, path: str, allowed: tuple, default: Any) -> Any:
        val = self.string(d, key, path, default=default)
        if val is not default and val not in allowed:
            self.error(f"{path}{key}: must be one of {', '.join(allowed)} (got {val!r})")
            return default
        return val

    def duration(self, d: dict, key: str, path: str, default: str) -> float:
        raw = d.get(key, default)
        try:
            return parse_duration(raw, f"{path}{key}")
        except ValueError as e:
            self.error(str(e))
            return parse_duration(default, key)


def _validate_target(v: _Validator, entry: Any, idx: int, seen_labels: set[str]) -> Target | None:
    path = f"targets[{idx}]."
    if not isinstance(entry, dict):
        v.error(f"targets[{idx}]: expected a mapping with label and url")
        return None
    v.check_keys(entry, {"label", "url"}, path)
    label = v.string(entry, "label", path, required=True)
    url = v.string(entry, "url", path, required=True)
    ok = True
    if label is not None:
        if not _LABEL_RE.match(label):
            v.error(
                f"{path}label: invalid label {label!r} "
                f"(allowed: letters, digits, dot, underscore, hyphen — it becomes a filename)"
            )
            ok = False
        elif label in seen_labels:
            v.error(f"{path}label: duplicate label {label!r}")
            ok = False
        else:
            seen_labels.add(label)
    if url is not None and not re.match(r"^https?://", url):
        v.error(f"{path}url: invalid URL {url!r} (expected http:// or https://)")
        ok = False
    if label is None or url is None or not ok:
        return None
    return Target(label=label, url=url)


def _validate_s3(v: _Validator, d: dict) -> S3Cfg | None:
    path = "upload.s3."
    v.check_keys(
        d, {"bucket", "prefix", "region", "endpoint_url", "sse", "kms_key_id", "storage_class"}, path
    )
    bucket = v.string(d, "bucket", path, required=True)
    prefix = v.string(d, "prefix", path, default="")
    region = v.string(d, "region", path)
    endpoint_url = v.string(d, "endpoint_url", path)
    sse = v.string(d, "sse", path)
    kms_key_id = v.string(d, "kms_key_id", path)
    storage_class = v.string(d, "storage_class", path)

    if region is None and endpoint_url is None:
        v.error(f"{path}region: required (unless endpoint_url is set for non-AWS S3)")
    if sse is not None and sse not in SSE_VALUES:
        v.error(f"{path}sse: must be one of {', '.join(SSE_VALUES)} (got {sse!r})")
    if kms_key_id is not None and sse != "aws:kms":
        v.error(f"{path}kms_key_id: requires sse: aws:kms")
    if prefix and not prefix.endswith("/"):
        prefix = prefix + "/"
    if bucket is None:
        return None
    return S3Cfg(
        bucket=bucket,
        prefix=prefix or "",
        region=region,
        endpoint_url=endpoint_url,
        sse=sse,
        kms_key_id=kms_key_id,
        storage_class=storage_class,
    )


def _validate_sftp(v: _Validator, d: dict) -> SftpCfg | None:
    path = "upload.sftp."
    v.check_keys(d, {"host", "port", "username", "key_file", "remote_dir", "known_hosts"}, path)
    host = v.string(d, "host", path, required=True)
    port = v.integer(d, "port", path, default=22, lo=1, hi=65535)
    username = v.string(d, "username", path, required=True)
    key_file = v.string(d, "key_file", path)
    remote_dir = v.string(d, "remote_dir", path, required=True)
    known_hosts = v.string(d, "known_hosts", path, required=True)

    if remote_dir and remote_dir != "/" and remote_dir.endswith("/"):
        remote_dir = remote_dir.rstrip("/")
    if host is None or username is None or remote_dir is None or known_hosts is None:
        return None
    return SftpCfg(
        host=host,
        port=port,
        username=username,
        key_file=Path(key_file) if key_file else None,
        remote_dir=remote_dir,
        known_hosts=Path(known_hosts),
    )


def load_config(path: Path) -> Config:
    """Load and validate the YAML config; raises ConfigError with all problems."""
    path = Path(path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError([f"config file not found: {path}"]) from None
    except OSError as e:
        raise ConfigError([f"cannot read config file {path}: {e}"]) from None

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as e:
        raise ConfigError([f"invalid YAML in {path}: {e}"]) from None

    if data is None:
        raise ConfigError([f"config file is empty: {path}"])
    if not isinstance(data, dict):
        raise ConfigError([f"top level of {path} must be a mapping (key: value), got {type(data).__name__}"])

    v = _Validator()
    v.check_keys(
        data,
        {"scrape_interval", "scrape_timeout", "retention", "output_dir", "log", "csv",
         "metric_filters", "targets", "upload"},
        "",
    )

    scrape_interval = v.duration(data, "scrape_interval", "", "5m")
    scrape_timeout = v.duration(data, "scrape_timeout", "", "10s")
    retention = v.duration(data, "retention", "", "7d")

    output_dir_s = v.string(data, "output_dir", "", required=True)
    output_dir = Path(output_dir_s) if output_dir_s else Path(".")

    if scrape_interval < 1.0:
        v.error("scrape_interval: must be at least 1s")
    if scrape_timeout >= scrape_interval:
        v.error(
            f"scrape_timeout: must be smaller than scrape_interval "
            f"({scrape_timeout:g}s >= {scrape_interval:g}s)"
        )
    if retention < scrape_interval:
        v.warnings.append(
            f"retention ({retention:g}s) is smaller than scrape_interval ({scrape_interval:g}s); "
            f"files may be deleted shortly after creation"
        )

    log_d = v.section(data, "log", "")
    v.check_keys(log_d, {"level", "path"}, "log.")
    log_level = v.enum(log_d, "level", "log.", LOG_LEVELS, "INFO")
    log_path_s = v.string(log_d, "path", "log.")
    log = LogCfg(level=log_level, path=Path(log_path_s) if log_path_s else None)

    csv_d = v.section(data, "csv", "")
    v.check_keys(csv_d, {"delimiter", "timestamp_format", "compress"}, "csv.")
    delimiter = v.string(csv_d, "delimiter", "csv.", default=",")
    if delimiter is not None and (len(delimiter) != 1 or delimiter in ('"', "\n", "\r")):
        v.error('csv.delimiter: must be a single character and not `"` or a newline')
        delimiter = ","
    timestamp_format = v.enum(csv_d, "timestamp_format", "csv.", TIMESTAMP_FORMATS, "iso8601")
    compress = v.enum(csv_d, "compress", "csv.", COMPRESS_VALUES, "none")
    csv_cfg = CsvCfg(
        delimiter=delimiter or ",", timestamp_format=timestamp_format, compress=compress
    )

    filt_d = v.section(data, "metric_filters", "")
    v.check_keys(filt_d, {"exclude"}, "metric_filters.")
    exclude_patterns: list[re.Pattern] = []
    exclude_raw = filt_d.get("exclude", [])
    if exclude_raw is None:
        exclude_raw = []
    if not isinstance(exclude_raw, list):
        v.error("metric_filters.exclude: expected a list of regex strings")
    else:
        for i, pat in enumerate(exclude_raw):
            if not isinstance(pat, str):
                v.error(f"metric_filters.exclude[{i}]: expected a regex string, got {type(pat).__name__}")
                continue
            try:
                exclude_patterns.append(re.compile(pat))
            except re.error as e:
                v.error(f"metric_filters.exclude[{i}]: invalid regex {pat!r}: {e}")
    filters = Filters(exclude=tuple(exclude_patterns))

    targets: list[Target] = []
    targets_raw = data.get("targets")
    if targets_raw is None:
        v.error("targets: required (at least one target)")
    elif not isinstance(targets_raw, list):
        v.error("targets: expected a list of {label, url} entries")
    elif not targets_raw:
        v.error("targets: must contain at least one target")
    else:
        seen: set[str] = set()
        for i, entry in enumerate(targets_raw):
            t = _validate_target(v, entry, i, seen)
            if t:
                targets.append(t)

    upload_d = v.section(data, "upload", "")
    v.check_keys(upload_d, {"target", "s3", "sftp", "layout"}, "upload.")
    upload_target = v.enum(upload_d, "target", "upload.", UPLOAD_TARGETS, "none")
    upload_layout = v.enum(upload_d, "layout", "upload.", LAYOUT_VALUES, "flat")
    s3_cfg: S3Cfg | None = None
    sftp_cfg: SftpCfg | None = None
    if upload_target == "s3":
        s3_d = upload_d.get("s3")
        if not isinstance(s3_d, dict):
            v.error('upload.s3: required when upload.target is "s3"')
        else:
            s3_cfg = _validate_s3(v, s3_d)
        if importlib.util.find_spec("boto3") is None:
            v.error(
                'upload.target is "s3" but boto3 is not installed; install with: '
                "python3.12 -m pip install boto3 (or pip install \"promcsv[s3]\")"
            )
    elif "s3" in upload_d:
        # Present but unused: harmless, but validate its shape so a later switch to s3 works.
        s3_d = upload_d.get("s3")
        if isinstance(s3_d, dict):
            _validate_s3(v, s3_d)

    if upload_target == "sftp":
        sftp_d = upload_d.get("sftp")
        if not isinstance(sftp_d, dict):
            v.error('upload.sftp: required when upload.target is "sftp"')
        else:
            sftp_cfg = _validate_sftp(v, sftp_d)
        if importlib.util.find_spec("paramiko") is None:
            v.error(
                'upload.target is "sftp" but paramiko is not installed; install with: '
                "python3.12 -m pip install paramiko (or pip install \"promcsv[sftp]\")"
            )
    elif "sftp" in upload_d:
        # Present but unused: validate its shape so a later switch to sftp works.
        sftp_d = upload_d.get("sftp")
        if isinstance(sftp_d, dict):
            _validate_sftp(v, sftp_d)

    if v.errors:
        raise ConfigError(v.errors)

    return Config(
        scrape_interval=scrape_interval,
        scrape_timeout=scrape_timeout,
        retention=retention,
        output_dir=output_dir,
        log=log,
        csv=csv_cfg,
        filters=filters,
        targets=tuple(targets),
        upload=UploadCfg(target=upload_target, s3=s3_cfg, sftp=sftp_cfg, layout=upload_layout),
        warnings=tuple(v.warnings),
    )
