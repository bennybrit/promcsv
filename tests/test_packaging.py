"""Artifact-contract tests: things no single module owns but a release breaks.

These guard the repo-level files (example config, spec, unit) against
drifting apart - failures here mean a broken release, not broken code.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import promcsv
from promcsv.config import load_config

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "packaging" / "python3.12-promcsv.spec"
DATA = REPO / "src" / "promcsv" / "data"
UNIT = DATA / "promcsv.service"


def test_example_config_always_validates():
    cfg = load_config(DATA / "config.example.yaml")
    assert [t.label for t in cfg.targets] == ["app-1", "app-2", "app-3"]
    assert cfg.upload.target == "none"
    assert cfg.upload.layout == "flat"
    assert cfg.csv.compress == "none"
    assert cfg.scrape_interval == 300.0
    assert cfg.warnings == ()  # the shipped example must not warn either


def test_version_consistent_across_pyproject_package_and_spec():
    with open(REPO / "pyproject.toml", "rb") as fh:
        pyproject_version = tomllib.load(fh)["project"]["version"]
    assert promcsv.__version__ == pyproject_version

    m = re.search(r"^Version:\s+(\S+)\s*$", SPEC.read_text(), re.MULTILINE)
    assert m, "spec has no Version tag"
    assert m.group(1) == pyproject_version


def test_unit_file_matches_spec_rewrite_contract():
    """The spec rewrites the unit's ExecStart path with sed; if the unit's
    wording changes, the sed silently no-ops and the RPM ships a unit that
    points at a nonexistent binary. Pin both sides of the contract."""
    unit = UNIT.read_text()
    spec = SPEC.read_text()
    assert "ExecStart=/usr/local/bin/promcsv -c /etc/promcsv/config.yaml" in unit
    assert "s|/usr/local/bin/promcsv|%{_bindir}/promcsv|" in spec


def test_unit_file_operational_invariants():
    unit = UNIT.read_text()
    assert "Type=notify" in unit
    assert "WatchdogSec=" in unit
    assert "RestartPreventExitStatus=2" in unit  # config errors must not restart-loop
    assert "User=promcsv" in unit
    assert "EnvironmentFile=-/etc/promcsv/env" in unit
    assert "ReadWritePaths=/var/data/promcsv" in unit


def test_package_data_readable_via_importlib_resources():
    """Guards the package-data wiring in any install mode (editable, wheel, zip)."""
    from importlib.resources import files

    data = files("promcsv").joinpath("data")
    for name in ("config.example.yaml", "promcsv.service", "promcsv.logrotate", "env"):
        assert data.joinpath(name).read_text(encoding="utf-8")


def test_env_template_is_safe_by_default():
    env = (DATA / "env").read_text(encoding="utf-8")
    for placeholder in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "PROMCSV_SFTP_PASSWORD"):
        assert placeholder in env
    active = [ln for ln in env.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert active == []  # nothing may be uncommented in the shipped template


def test_spec_installs_env_file_noreplace_0600():
    spec = SPEC.read_text()
    assert "install -D -m 0600 src/promcsv/data/env" in spec
    assert "%config(noreplace) %attr(0600,root,root) %{_sysconfdir}/promcsv/env" in spec
