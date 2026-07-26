"""CLI tests: flags, exit codes, validate-config report, logging setup."""

from __future__ import annotations

import logging
import logging.handlers

import pytest

from promcsv import __version__
from promcsv.cli import main, setup_logging
from promcsv.lifecycle import LockHeldError
from promcsv.runner import Runner


@pytest.fixture(autouse=True)
def clean_root_logger():
    """setup_logging mutates the global root logger; restore it around each test."""
    root = logging.getLogger()
    before_handlers = list(root.handlers)
    before_level = root.level
    prom_level = logging.getLogger("promcsv").level
    yield
    root.handlers[:] = before_handlers
    root.setLevel(before_level)
    logging.getLogger("promcsv").setLevel(prom_level)


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert f"promcsv {__version__}" in capsys.readouterr().out


def test_missing_config_flag_exits_2():
    with pytest.raises(SystemExit) as e:
        main([])
    assert e.value.code == 2


def test_nonexistent_config_file(tmp_path, capsys):
    assert main(["-c", str(tmp_path / "nope.yaml")]) == 2
    err = capsys.readouterr().err
    assert "config INVALID" in err and "not found" in err


def test_validate_config_ok(write_config, tmp_path, capsys):
    path = write_config(
        {
            "output_dir": str(tmp_path / "not-created"),
            "targets": [
                {"label": "mme", "url": "http://127.0.0.10:39090/metrics"},
                {"label": "sgw-cp", "url": "http://127.0.0.13:39094/metrics"},
            ],
        }
    )
    assert main(["-c", str(path), "--validate-config"]) == 0
    out = capsys.readouterr().out
    assert "config OK" in out
    assert "mme" in out and "http://127.0.0.10:39090/metrics" in out
    assert "does not exist (will be created at startup)" in out
    assert "upload: none" in out
    assert not (tmp_path / "not-created").exists()  # validate never creates dirs


def test_validate_config_invalid_lists_all_errors(write_config, capsys):
    path = write_config({"scrape_intervall": "5m", "log": {"level": "NOPE"}})
    assert main(["-c", str(path), "--validate-config"]) == 2
    err = capsys.readouterr().err
    assert "config INVALID (2 errors)" in err
    assert 'did you mean "scrape_interval"' in err
    assert "log.level" in err


def test_validate_config_warning_on_stderr(write_config, capsys):
    path = write_config({"scrape_interval": "5m", "retention": "1m"})
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "warning: retention" in capsys.readouterr().err


def test_once_wiring_and_exit_code_propagation(write_config, monkeypatch):
    calls = {}

    def fake_run(self, once=False, install_signals=True):
        calls["once"] = once
        return 7

    monkeypatch.setattr(Runner, "run", fake_run)
    assert main(["-c", str(write_config()), "--once"]) == 7
    assert calls["once"] is True


def test_unhandled_exception_logs_critical_exits_1(write_config, monkeypatch, caplog):
    def boom(self, once=False, install_signals=True):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(Runner, "run", boom)
    with caplog.at_level(logging.CRITICAL):
        assert main(["-c", str(write_config())]) == 1
    crit = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert crit and crit[0].exc_info is not None  # traceback attached


def test_lock_held_exits_1_with_message(write_config, monkeypatch, capsys, caplog):
    def locked(self, once=False, install_signals=True):
        raise LockHeldError("another promcsv instance is using this output_dir")

    monkeypatch.setattr(Runner, "run", locked)
    with caplog.at_level(logging.CRITICAL):
        assert main(["-c", str(write_config())]) == 1
    assert "another promcsv instance" in capsys.readouterr().err


def _pretend_boto3(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec

    def fake_find_spec(name, *a, **k):
        return object() if name == "boto3" else real(name, *a, **k)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)


def test_validate_config_reports_s3_with_all_extras(write_config, tmp_path, monkeypatch, capsys):
    _pretend_boto3(monkeypatch)
    path = write_config(
        {
            "upload": {
                "target": "s3",
                "s3": {
                    "bucket": "b",
                    "prefix": "core",
                    "region": "eu-west-1",
                    "endpoint_url": "http://minio:9000",
                    "sse": "aws:kms",
                    "kms_key_id": "k1",
                    "storage_class": "STANDARD_IA",
                },
            }
        }
    )
    assert main(["-c", str(path), "--validate-config"]) == 0
    out = capsys.readouterr().out
    assert "upload: s3" in out and "bucket=b" in out and "prefix=core/" in out
    assert "sse=aws:kms" in out and "kms_key_id=k1" in out and "storage_class=STANDARD_IA" in out


def test_validate_config_reports_s3_minimal(write_config, monkeypatch, capsys):
    _pretend_boto3(monkeypatch)
    path = write_config(
        {"upload": {"target": "s3", "s3": {"bucket": "b", "endpoint_url": "http://minio:9000"}}}
    )
    assert main(["-c", str(path), "--validate-config"]) == 0
    out = capsys.readouterr().out
    assert "prefix=(none)" in out and "region=(endpoint_url)" in out


def test_validate_config_not_writable_dir(write_config, tmp_path, monkeypatch, capsys):
    (tmp_path / "out").mkdir()
    monkeypatch.setattr("promcsv.cli.os.access", lambda *a, **k: False)
    assert main(["-c", str(write_config()), "--validate-config"]) == 0
    assert "exists, NOT writable" in capsys.readouterr().out


def test_validate_config_odd_duration_renders_in_seconds(write_config, capsys):
    path = write_config({"scrape_interval": "90s"})
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "scrape_interval: 90s (90s)" in capsys.readouterr().out


def test_faulthandler_failure_tolerated(write_config, monkeypatch):
    import faulthandler

    def broken_enable(*a, **k):
        raise ValueError("no fileno")

    monkeypatch.setattr(faulthandler, "enable", broken_enable)
    monkeypatch.setattr(Runner, "run", lambda self, once=False, install_signals=True: 0)
    assert main(["-c", str(write_config())]) == 0


def test_late_config_error_exits_2(write_config, monkeypatch, caplog):
    from promcsv.config import ConfigError

    def late(self, once=False, install_signals=True):
        raise ConfigError(["boto3 vanished"])

    monkeypatch.setattr(Runner, "run", late)
    with caplog.at_level(logging.CRITICAL):
        assert main(["-c", str(write_config())]) == 2
    assert any("configuration error" in m for m in caplog.messages)


def test_startup_banner_and_config_warnings_logged(write_config, caplog):
    path = write_config({"scrape_interval": "5m", "retention": "1m"})
    import promcsv.cli as cli_mod

    with caplog.at_level(logging.INFO):
        # run --once against an unreachable target: banner + warning land before the cycle
        assert cli_mod.main(["-c", str(path), "--once"]) == 1
    assert any("promcsv" in m and "starting" in m for m in caplog.messages)
    assert any("retention" in m for m in caplog.messages)


def test_setup_logging_stdout_and_levels(make_config):
    cfg = make_config({"log": {"level": "DEBUG"}})
    setup_logging(cfg)
    root = logging.getLogger()
    assert any(
        type(h) is logging.StreamHandler for h in root.handlers
    )
    assert root.level == logging.WARNING  # third-party noise floor
    assert logging.getLogger("promcsv").level == logging.DEBUG
    assert logging.getLogger("urllib3").getEffectiveLevel() == logging.WARNING


def test_setup_logging_file_uses_watched_handler(make_config, tmp_path):
    log_path = tmp_path / "logs" / "promcsv.log"
    cfg = make_config({"log": {"level": "INFO", "path": str(log_path)}})
    setup_logging(cfg)
    handlers = [
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.WatchedFileHandler)
    ]
    assert handlers
    logging.getLogger("promcsv").info("hello file")
    for h in handlers:
        h.flush()
    assert "hello file" in log_path.read_text()


def test_validate_config_reports_compress(write_config, capsys):
    path = write_config({"csv": {"compress": "gzip"}})
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "compress=gzip" in capsys.readouterr().out


def _pretend_paramiko(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec

    def fake_find_spec(name, *a, **k):
        return object() if name == "paramiko" else real(name, *a, **k)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)


SFTP_SECTION = {
    "host": "sftp.example.com",
    "username": "metrics",
    "remote_dir": "/upload/mc",
    "known_hosts": "/etc/promcsv/known_hosts",
}


def test_validate_config_reports_sftp_key_auth(write_config, monkeypatch, capsys):
    _pretend_paramiko(monkeypatch)
    path = write_config(
        {"upload": {"target": "sftp", "sftp": {**SFTP_SECTION, "key_file": "/etc/promcsv/k"}}}
    )
    assert main(["-c", str(path), "--validate-config"]) == 0
    out = capsys.readouterr().out
    assert "upload: sftp" in out and "host=sftp.example.com" in out and "port=22" in out
    assert "remote_dir=/upload/mc" in out and "auth=key_file" in out
    assert "known_hosts=/etc/promcsv/known_hosts" in out


def test_validate_config_reports_sftp_env_password_auth(write_config, monkeypatch, capsys):
    _pretend_paramiko(monkeypatch)
    path = write_config({"upload": {"target": "sftp", "sftp": SFTP_SECTION}})
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "auth=env-password" in capsys.readouterr().out


def test_validate_config_reports_layout(write_config, monkeypatch, capsys):
    _pretend_boto3(monkeypatch)
    path = write_config(
        {
            "upload": {
                "target": "s3",
                "layout": "per-target",
                "s3": {"bucket": "b", "region": "r"},
            }
        }
    )
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "layout=per-target" in capsys.readouterr().out


def test_validate_config_reports_default_layout_sftp(write_config, monkeypatch, capsys):
    _pretend_paramiko(monkeypatch)
    path = write_config({"upload": {"target": "sftp", "sftp": SFTP_SECTION}})
    assert main(["-c", str(path), "--validate-config"]) == 0
    assert "layout=flat" in capsys.readouterr().out


# --- v1.4.0: --print-* flags -------------------------------------------------


def test_print_config_roundtrips_through_validator(tmp_path, capsys):
    assert main(["--print-config"]) == 0
    out = capsys.readouterr().out
    cfg_path = tmp_path / "printed.yaml"
    cfg_path.write_text(out, encoding="utf-8")
    from promcsv.config import load_config

    cfg = load_config(cfg_path)
    assert [t.label for t in cfg.targets] == ["app-1", "app-2", "app-3"]


def test_print_unit_contents(capsys):
    assert main(["--print-unit"]) == 0
    out = capsys.readouterr().out
    assert "Type=notify" in out
    assert "ExecStart=/usr/local/bin/promcsv" in out  # wheel-correct path, printed verbatim


def test_print_logrotate_contents(capsys):
    assert main(["--print-logrotate"]) == 0
    assert "/var/log/promcsv" in capsys.readouterr().out


def test_print_env_safe_template(capsys):
    assert main(["--print-env"]) == 0
    out = capsys.readouterr().out
    for placeholder in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "PROMCSV_SFTP_PASSWORD"):
        assert placeholder in out
    active = [ln for ln in out.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert active == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--print-config", "--print-unit"],
        ["--print-config", "--once"],
        ["--print-env", "--validate-config"],
        ["--once", "--validate-config"],
    ],
)
def test_mode_flags_mutually_exclusive(argv):
    with pytest.raises(SystemExit) as e:
        main(argv)
    assert e.value.code == 2  # one uniform argparse rule, no precedence


def test_print_flag_ignores_config_entirely(tmp_path, capsys):
    # -c points at a nonexistent file: proof the config is never read
    assert main(["-c", str(tmp_path / "nope.yaml"), "--print-env"]) == 0
    assert "PROMCSV_SFTP_PASSWORD" in capsys.readouterr().out
