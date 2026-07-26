"""Artifact-contract tests: things no single module owns but a release breaks.

These guard the repo-level files (example config, spec, unit) against
drifting apart - failures here mean a broken release, not broken code.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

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


USAGE = REPO / "docs" / "USAGE.md"
README = REPO / "README.md"


def test_usage_guide_contains_all_manual_sections():
    usage = USAGE.read_text(encoding="utf-8")
    for heading in (
        "## Configuration",
        "## CSV format (for consumers)",
        "## Directory lifecycle",
        "## S3 upload support",
        "## SFTP upload support",
        "## Monitoring and alerting",
        "## Operational notes and best practices",
    ):
        assert heading in usage


def test_readme_is_a_landing_page():
    readme = README.read_text(encoding="utf-8")
    assert "pip install promcsv" in readme
    # manual sections must NOT be duplicated in the README (single source: USAGE.md)
    for heading in ("## CSV format", "## Monitoring and alerting", "## Directory lifecycle"):
        assert heading not in readme


def test_readme_doc_links_are_pinned_to_the_release_tag():
    """PyPI pages are immutable; their links must point at the matching tag's
    docs forever. Doubles as a fourth version-consistency check: bumping the
    version without updating the README links fails here."""
    readme = README.read_text(encoding="utf-8")
    pinned = f"blob/v{promcsv.__version__}/"
    assert f"{pinned}docs/USAGE.md" in readme
    assert f"{pinned}src/promcsv/data/config.example.yaml" in readme
    assert "blob/main/" not in readme  # no rot-prone links


def test_spec_changelog_weekdays_match_dates():
    """rpmbuild warns 'bogus date in %changelog' when the weekday is wrong;
    validate every entry so it can never ship again."""
    from datetime import datetime

    entries = re.findall(
        r"^\* (\w{3}) (\w{3} \d{2} \d{4}) ", SPEC.read_text(), re.MULTILINE
    )
    assert entries, "no changelog entries found"
    for claimed_day, date_str in entries:
        actual_day = datetime.strptime(date_str, "%b %d %Y").strftime("%a")
        assert claimed_day == actual_day, f"{date_str} is a {actual_day}, not {claimed_day}"


# --- release guard (packaging/check_tag_version.py) --------------------------


GUARD = REPO / "packaging" / "check_tag_version.py"


def _run_guard(*args, cwd=None):
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, str(GUARD), *args], capture_output=True, text=True, cwd=cwd
    )


def test_guard_accepts_matching_tag():
    r = _run_guard(f"v{promcsv.__version__}")
    assert r.returncode == 0, r.stderr
    assert "release guard OK" in r.stdout


def test_guard_rejects_version_mismatch():
    r = _run_guard("v0.0.1")
    assert r.returncode == 1
    assert "does not match pyproject version" in r.stderr


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2", "v1.2.3.4", "release-1", ""])
def test_guard_rejects_malformed_tags(tag):
    r = _run_guard(tag)
    assert r.returncode == 1
    assert "malformed tag" in r.stderr


def _scratch_repo(tmp_path, version="9.9.9"):
    """Git repo with main at M2 and a stray branch commit S never merged."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8"
    )
    git = lambda *a: subprocess.run(  # noqa: E731
        ["git", *a], cwd=repo, capture_output=True, text=True, check=True
    )
    git("init", "-q", "-b", "main")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "M1")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "M2")
    git("checkout", "-q", "-b", "stray", "main~1")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "S")
    return repo, git


def test_guard_ancestor_pass(tmp_path):
    repo, git = _scratch_repo(tmp_path)
    git("checkout", "-q", "main~1")  # M1: an ancestor of main
    r = _run_guard(
        "v9.9.9", "--pyproject", str(repo / "pyproject.toml"),
        "--require-ancestor-of", "main", cwd=repo,
    )
    assert r.returncode == 0, r.stderr


def test_guard_ancestor_fail(tmp_path):
    repo, git = _scratch_repo(tmp_path)
    git("checkout", "-q", "stray")  # S: never reached main
    r = _run_guard(
        "v9.9.9", "--pyproject", str(repo / "pyproject.toml"),
        "--require-ancestor-of", "main", cwd=repo,
    )
    assert r.returncode == 1
    assert "not an ancestor" in r.stderr
