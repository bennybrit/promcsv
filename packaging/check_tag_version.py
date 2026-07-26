#!/usr/bin/env python3
"""Release guard: verify a git tag matches the packaged version.

Used by .github/workflows/release.yml before anything irreversible runs:

    check_tag_version.py v1.4.2 --require-ancestor-of origin/main

Exit codes: 0 ok, 1 guard failed, 2 usage error. With --require-ancestor-of,
HEAD (the tagged commit in the release checkout) must be an ancestor of the
given ref - a tag pointing at a commit that never reached main fails here.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def check(tag: str, pyproject: Path, ancestor_of: str | None, cwd: Path) -> str | None:
    """Return an error message, or None when all guards pass."""
    if not _TAG_RE.match(tag):
        return f"malformed tag {tag!r}: expected vMAJOR.MINOR.PATCH (e.g. v1.4.2)"

    with open(pyproject, "rb") as fh:
        version = tomllib.load(fh)["project"]["version"]
    if tag != f"v{version}":
        return f"tag {tag!r} does not match pyproject version {version!r} (expected v{version})"

    if ancestor_of is not None:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", "HEAD", ancestor_of],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return (
                f"the tagged commit is not an ancestor of {ancestor_of}: refusing to "
                f"release a commit that never reached main ({result.stderr.strip() or 'not an ancestor'})"
            )
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="git tag name, e.g. v1.4.2")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "pyproject.toml",
        help="path to pyproject.toml (default: repo root)",
    )
    parser.add_argument(
        "--require-ancestor-of",
        metavar="REF",
        help="also require HEAD to be an ancestor of REF (e.g. origin/main)",
    )
    args = parser.parse_args(argv)

    error = check(args.tag, args.pyproject, args.require_ancestor_of, Path.cwd())
    if error:
        print(f"release guard FAILED: {error}", file=sys.stderr)
        return 1
    print(f"release guard OK: {args.tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
