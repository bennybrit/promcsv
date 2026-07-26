"""Command-line entry point: flags, logging setup, exit codes, crash forensics.

Exit codes: 0 ok, 1 runtime fatal, 2 config error (systemd's
RestartPreventExitStatus=2 keeps config errors out of restart loops).
"""

from __future__ import annotations

import argparse
import faulthandler
import importlib.resources
import logging
import logging.handlers
import os
import sys
import time

from . import __version__
from .config import Config, ConfigError, load_config
from .lifecycle import LockHeldError
from .runner import Runner

log = logging.getLogger(__name__)


def setup_logging(cfg: Config) -> None:
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime  # UTC, matching CSV filenames/rows
    if cfg.log.path is not None:
        cfg.log.path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.handlers.WatchedFileHandler(cfg.log.path, encoding="utf-8")
    else:
        handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.WARNING)  # third-party noise floor (urllib3, botocore)
    logging.getLogger("promcsv").setLevel(cfg.log.level)


def _dir_status(cfg: Config) -> str:
    d = cfg.output_dir
    if d.is_dir():
        return "exists, writable" if os.access(d, os.W_OK) else "exists, NOT writable"
    return "does not exist (will be created at startup)"


def _human_duration(seconds: float) -> str:
    for unit, div in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= div and seconds % div == 0:
            return f"{int(seconds // div)}{unit}"
    return f"{seconds:g}s"


def print_report(cfg: Config, path: str) -> None:
    out = [
        f"config OK: {path}",
        f"  scrape_interval: {cfg.scrape_interval:g}s ({_human_duration(cfg.scrape_interval)})"
        f"    scrape_timeout: {cfg.scrape_timeout:g}s"
        f"    retention: {cfg.retention:g}s ({_human_duration(cfg.retention)})",
        f"  output_dir: {cfg.output_dir} ({_dir_status(cfg)})",
        f"  csv: delimiter={cfg.csv.delimiter!r} timestamp_format={cfg.csv.timestamp_format}"
        f" compress={cfg.csv.compress}",
        f"  filters: {len(cfg.filters.exclude)} exclude",
        f"  targets ({len(cfg.targets)}):",
    ]
    width = max(len(t.label) for t in cfg.targets)
    out += [f"    {t.label:<{width}}  {t.url}" for t in cfg.targets]
    if cfg.upload.target == "s3":
        s3 = cfg.upload.s3
        extras = "".join(
            f" {k}={v}"
            for k, v in (
                ("endpoint_url", s3.endpoint_url),
                ("sse", s3.sse),
                ("kms_key_id", s3.kms_key_id),
                ("storage_class", s3.storage_class),
            )
            if v
        )
        out.append(
            f"  upload: s3  bucket={s3.bucket} prefix={s3.prefix or '(none)'}"
            f" region={s3.region or '(endpoint_url)'}{extras} layout={cfg.upload.layout}"
        )
    elif cfg.upload.target == "sftp":
        sftp = cfg.upload.sftp
        auth = "key_file" if sftp.key_file else "env-password"
        out.append(
            f"  upload: sftp  host={sftp.host} port={sftp.port} username={sftp.username}"
            f" remote_dir={sftp.remote_dir} auth={auth} known_hosts={sftp.known_hosts}"
            f" layout={cfg.upload.layout}"
        )
    else:
        out.append("  upload: none (files remain in ready/ until retention)")
    if cfg.warnings:
        out.append("  warnings:")
        out += [f"    - {w}" for w in cfg.warnings]
    print("\n".join(out))


# --print-* flag dest -> package-data file it emits verbatim
_PRINTABLES = {
    "print_config": "config.example.yaml",
    "print_unit": "promcsv.service",
    "print_logrotate": "promcsv.logrotate",
    "print_env": "env",
}


def _print_resource(name: str) -> int:
    data = importlib.resources.files("promcsv").joinpath("data", name)
    sys.stdout.write(data.read_text(encoding="utf-8"))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="promcsv",
        description="Scrape Prometheus endpoints and export per-target CSV files.",
    )
    parser.add_argument(
        "-c", "--config", metavar="FILE",
        help="path to config YAML (required except with --print-* flags)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-config", action="store_true", help="validate the config, print a report, exit"
    )
    mode.add_argument(
        "--once", action="store_true", help="run a single scrape cycle and exit (testing / cron fallback)"
    )
    mode.add_argument(
        "--print-config", action="store_true", help="print the example configuration and exit"
    )
    mode.add_argument(
        "--print-unit", action="store_true",
        help="print the systemd unit and exit (its ExecStart assumes /usr/local/bin/promcsv; "
             "edit it if 'command -v promcsv' shows a different path)",
    )
    mode.add_argument(
        "--print-logrotate", action="store_true", help="print the logrotate snippet and exit"
    )
    mode.add_argument(
        "--print-env", action="store_true", help="print the /etc/promcsv/env template and exit"
    )
    parser.add_argument("--version", action="version", version=f"promcsv {__version__}")
    args = parser.parse_args(argv)

    for flag, resource in _PRINTABLES.items():
        if getattr(args, flag):
            return _print_resource(resource)

    if not args.config:
        parser.error("the following arguments are required: -c/--config")

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"config INVALID ({len(e.errors)} error{'s' if len(e.errors) != 1 else ''}):",
              file=sys.stderr)
        for err in e.errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    if args.validate_config:
        print_report(cfg, args.config)
        for w in cfg.warnings:
            print(f"warning: {w}", file=sys.stderr)
        return 0

    setup_logging(cfg)
    try:
        faulthandler.enable()
    except (AttributeError, ValueError):  # stderr without fileno (captured/detached)
        pass
    for w in cfg.warnings:
        log.warning("%s", w)
    log.info(
        "promcsv %s starting (python %s, config %s): interval=%gs timeout=%gs retention=%gs "
        "targets=%d upload=%s output_dir=%s",
        __version__, sys.version.split()[0], args.config, cfg.scrape_interval,
        cfg.scrape_timeout, cfg.retention, len(cfg.targets), cfg.upload.target, cfg.output_dir,
    )
    try:
        return Runner(cfg).run(once=args.once)
    except ConfigError as e:  # late config problems (e.g. boto3 vanished after validation)
        log.critical("configuration error: %s", e)
        return 2
    except LockHeldError as e:
        log.critical("%s", e)
        print(str(e), file=sys.stderr)
        return 1
    except Exception:
        log.critical("unhandled exception; exiting", exc_info=True)
        return 1


if __name__ == "__main__":  # pragma: no cover - exercised only via python -m
    sys.exit(main())
