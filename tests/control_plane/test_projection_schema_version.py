"""W3 guard: PROJECTION_SCHEMA_VERSION must move with reducer changes, or carry a NO_STATE_CHANGE marker.

The projection checkpoint identity is the explicit PROJECTION_SCHEMA_VERSION
constant (docs/operations/projection-schema-version.md). Reducer source files
may not change without either a version bump or an explicit "no state change"
marker committed in the same diff, so the manual bump step cannot be forgotten
silently.

The guard compares the reducer files against the version recorded on the
previous main commit:
  * reducer files changed + version unchanged + no marker in the diff -> FAIL
  * reducer files changed + version bumped -> PASS
  * reducer files changed + marker added in the diff -> PASS
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
CHECKPOINT = ROOT / "herdr_engineering" / "control_plane" / "projection_checkpoint.py"

REDUCER_FILES = [
    "herdr_engineering/control_plane/repo.py",
    "herdr_engineering/control_plane/bridge.py",
    "herdr_engineering/control_plane/projection_checkpoint.py",
    "herdr_engineering/control_plane/projection_recovery.py",
    "herdr_engineering/control_plane/projection_refresh.py",
    "herdr_engineering/control_plane/projection_store.py",
]

VERSION_RE = re.compile(r"^PROJECTION_SCHEMA_VERSION\s*=\s*(\d+)\s*$", re.MULTILINE)
MARKER_RE = re.compile(r"NO_STATE_CHANGE\b")


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True
    ).stdout


def _current_version():
    match = VERSION_RE.search(CHECKPOINT.read_text(encoding="utf-8"))
    assert match, "PROJECTION_SCHEMA_VERSION constant is missing from projection_checkpoint.py"
    return int(match.group(1))


def _base_version():
    """Version on the merge-base with origin/main (or origin/main itself).

    Returns None when the base commit predates PROJECTION_SCHEMA_VERSION (the
    W3 switch itself); the caller treats that as the transition.
    """
    ref = (
        _git("merge-base", "HEAD", "origin/main").strip()
        or _git("rev-parse", "origin/main").strip()
    )
    text = _git("show", f"{ref}:herdr_engineering/control_plane/projection_checkpoint.py")
    match = VERSION_RE.search(text)
    return int(match.group(1)) if match else None


def test_reducer_change_requires_version_bump_or_marker():
    current = _current_version()
    base = _base_version()

    diff = _git("diff", "--unified=0", "origin/main...HEAD", "--", *REDUCER_FILES)
    changed = {
        line[3:]
        for line in diff.splitlines()
        if (line.startswith("+++ b/") or line.startswith("--- a/")) and len(line) > 6
    }
    reducer_changed = any(path in REDUCER_FILES for path in changed)
    if not reducer_changed:
        pytest.skip("no reducer files changed relative to origin/main")

    if base is None:
        # The W3 transition: the base predates the constant. The switch PR must
        # carry a NO_STATE_CHANGE marker (reducers unchanged) or a bump.
        marker_added = any(
            line.startswith("+") and MARKER_RE.search(line)
            for line in diff.splitlines()
            if not line.startswith("+++")
        )
        assert marker_added, (
            "the W3 switch changes reducer files without a version bump or a NO_STATE_CHANGE marker"
        )
        return

    bumped = current != base
    marker_added = any(
        line.startswith("+") and MARKER_RE.search(line)
        for line in diff.splitlines()
        if not line.startswith("+++")
    )
    assert bumped or marker_added, (
        "reducer files changed without bumping PROJECTION_SCHEMA_VERSION and without "
        "a NO_STATE_CHANGE marker. Bump the constant when restored state changes, or "
        "add a 'NO_STATE_CHANGE: <why>' line next to the constant when the change "
        "cannot alter restored state (see docs/operations/projection-schema-version.md)."
    )


def test_version_is_a_positive_integer():
    version = _current_version()
    assert version >= 1
    assert str(version).isdigit()


def test_code_fingerprint_alias_returns_the_version():
    """The deprecated code_fingerprint() alias must return the stable version string."""
    from herdr_engineering.control_plane.projection_checkpoint import (
        PROJECTION_SCHEMA_VERSION,
        code_fingerprint,
    )

    assert code_fingerprint() == str(PROJECTION_SCHEMA_VERSION)
