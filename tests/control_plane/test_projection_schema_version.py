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
  * reducer files changed + marker added next to the constant -> PASS

The marker must appear as an added line in projection_checkpoint.py within 10
lines of the PROJECTION_SCHEMA_VERSION constant, so rewording or re-wrapping
an existing marker comment elsewhere, or a string literal containing the token,
does not pass the guard.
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
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if result.returncode != 0:
        return None
    return result.stdout


def _current_version():
    match = VERSION_RE.search(CHECKPOINT.read_text(encoding="utf-8"))
    assert match, "PROJECTION_SCHEMA_VERSION constant is missing from projection_checkpoint.py"
    return int(match.group(1))


def _base_version():
    """Version on the merge-base with origin/main, or None when unavailable.

    None also covers a base commit that predates PROJECTION_SCHEMA_VERSION (the
    W3 switch itself) and checkouts without an origin/main ref; callers treat
    None as "no comparable base".
    """
    ref = _git("merge-base", "HEAD", "origin/main") or _git("rev-parse", "origin/main")
    if ref is None:
        return None
    text = _git("show", f"{ref.strip()}:herdr_engineering/control_plane/projection_checkpoint.py")
    if text is None:
        return None
    match = VERSION_RE.search(text)
    return int(match.group(1)) if match else None


def _marker_added_next_to_constant(diff):
    """True when an added line carries the marker within 10 lines of the constant.

    Scans the projection_checkpoint.py hunk of the diff: an added NO_STATE_CHANGE
    line counts only when it lies within 10 lines (in the new file) of the
    PROJECTION_SCHEMA_VERSION line, so a marker reworded elsewhere or a string
    literal containing the token does not pass.
    """
    in_checkpoint_hunk = False
    constant_line = None
    marker_lines = []
    new_line_no = 0
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            in_checkpoint_hunk = line[6:] == "herdr_engineering/control_plane/projection_checkpoint.py"
            continue
        if not in_checkpoint_hunk:
            continue
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            new_line_no = int(match.group(1)) if match else 0
            continue
        if line.startswith("+"):
            new_line_no += 1
            if VERSION_RE.match(line[1:]):
                constant_line = new_line_no
            elif MARKER_RE.search(line):
                marker_lines.append(new_line_no)
        elif line.startswith("-"):
            continue
        elif line.startswith(" "):
            new_line_no += 1
    if constant_line is None:
        # The constant itself may be unchanged (context); find it in the file.
        text = CHECKPOINT.read_text(encoding="utf-8")
        match = VERSION_RE.search(text)
        if match is None:
            return False
        constant_line = text[: match.start()].count("\n") + 1
    return any(abs(m - constant_line) <= 10 for m in marker_lines)


def test_reducer_change_requires_version_bump_or_marker():
    current = _current_version()
    base = _base_version()

    diff = _git("diff", "--unified=0", "origin/main...HEAD", "--", *REDUCER_FILES)
    if diff is None:
        pytest.skip("no origin/main ref to compare against")
    changed = {
        line[3:]
        for line in diff.splitlines()
        if (line.startswith("+++ b/") or line.startswith("--- a/")) and len(line) > 6
    }
    reducer_changed = any(path in REDUCER_FILES for path in changed)
    if not reducer_changed:
        pytest.skip("no reducer files changed relative to origin/main")

    marker = _marker_added_next_to_constant(diff)
    if base is None:
        # The W3 transition (or no comparable base): the switch PR must carry a
        # NO_STATE_CHANGE marker next to the constant.
        assert marker, (
            "the W3 switch changes reducer files without a version bump or a "
            "NO_STATE_CHANGE marker next to the constant"
        )
        return

    bumped = current != base
    assert bumped or marker, (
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
        checkpoint_identity,
        code_fingerprint,
    )

    assert code_fingerprint() == str(PROJECTION_SCHEMA_VERSION)
    assert checkpoint_identity() == str(PROJECTION_SCHEMA_VERSION)
