"""W3 guard: PROJECTION_SCHEMA_VERSION must move with state-shaping changes, or carry a NO_STATE_CHANGE marker.

The projection checkpoint identity is the explicit PROJECTION_SCHEMA_VERSION
constant (docs/operations/projection-schema-version.md). The old
code_fingerprint() hashed every control_plane module plus cli.py, host_policy.py
and llm_session_id.py, so ANY change to code that shapes restored checkpoint
state invalidated the checkpoint. The new identity is a constant and this guard
is the only thing that forces a bump, so it watches the full closure of modules
that capture or restore the checkpoint:

  * the projection machinery (projection_checkpoint/recovery/refresh/store,
    bridge, repo);
  * the owners whose export_checkpoint/restore_checkpoint state is captured:
    envelope (SourceLedger), inspector, host_metrics_store, mission_activity;
  * the reducers repo.py builds restored state through: graph,
    deployment_coordinator, deployment_escalation, deployments_monitor,
    deployment_actions, agent_identity, host_problems, journal_suppression,
    service_catalog, history_cursor, llm_stats, review_refs, usage_spend,
    plus the parent-package host_policy/llm_session_id.

Rules (same PR):
  * state-shaping module changed + version unchanged + no marker -> FAIL
  * version bumped -> PASS
  * NO_STATE_CHANGE marker added next to the constant in the same diff -> PASS

The marker must be an added line in projection_checkpoint.py within 10 lines of
the PROJECTION_SCHEMA_VERSION constant, so rewording an unrelated marker or a
string literal containing the token elsewhere does not pass. The guard skips
when there is no origin/main ref to compare against (shallow/single-branch
checkouts); CI runs a full clone.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
CHECKPOINT = ROOT / "herdr_engineering" / "control_plane" / "projection_checkpoint.py"

# Every module whose code shapes the captured or restored checkpoint state.
# This mirrors the old code_fingerprint() coverage (all control_plane *.py plus
# cli.py, host_policy.py, llm_session_id.py), narrowed to the state-shaping
# closure; see docs/operations/projection-schema-version.md.
STATE_SHAPING_FILES = [
    # projection machinery
    "herdr_engineering/control_plane/projection_checkpoint.py",
    "herdr_engineering/control_plane/projection_recovery.py",
    "herdr_engineering/control_plane/projection_refresh.py",
    "herdr_engineering/control_plane/projection_store.py",
    "herdr_engineering/control_plane/projection_history.py",
    "herdr_engineering/control_plane/projection_replay.py",
    "herdr_engineering/control_plane/recovery_checkpoint.py",
    "herdr_engineering/control_plane/bridge.py",
    "herdr_engineering/control_plane/repo.py",
    # captured/restored owner capsules
    "herdr_engineering/control_plane/envelope.py",
    "herdr_engineering/control_plane/inspector.py",
    "herdr_engineering/control_plane/inspector_snapshot.py",
    "herdr_engineering/control_plane/host_metrics_store.py",
    "herdr_engineering/control_plane/mission_activity.py",
    # reducers repo.py builds restored state through
    "herdr_engineering/control_plane/graph.py",
    "herdr_engineering/control_plane/deployment_coordinator.py",
    "herdr_engineering/control_plane/deployment_escalation.py",
    "herdr_engineering/control_plane/deployments_monitor.py",
    "herdr_engineering/control_plane/deployment_actions.py",
    "herdr_engineering/control_plane/agent_identity.py",
    "herdr_engineering/control_plane/host_problems.py",
    "herdr_engineering/control_plane/journal_suppression.py",
    "herdr_engineering/control_plane/service_catalog.py",
    "herdr_engineering/control_plane/history_cursor.py",
    "herdr_engineering/control_plane/llm_stats.py",
    "herdr_engineering/control_plane/review_refs.py",
    "herdr_engineering/control_plane/usage_spend.py",
    # parent-package modules folded into the restored state
    "herdr_engineering/host_policy.py",
    "herdr_engineering/llm_session_id.py",
    "herdr_engineering/cli.py",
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
    PROJECTION_SCHEMA_VERSION line, so rewording a marker elsewhere or a string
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
            # In a --unified=0 hunk the first line of the hunk is line c; do not
            # pre-increment, or every added line is counted one line late.
            new_line_no = int(match.group(1)) - 1 if match else 0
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


def test_state_shaping_change_requires_version_bump_or_marker():
    current = _current_version()
    base = _base_version()

    diff = _git("diff", "--unified=0", "origin/main...HEAD", "--", *STATE_SHAPING_FILES)
    if diff is None:
        pytest.skip("no origin/main ref to compare against")
    changed = {
        line[3:]
        for line in diff.splitlines()
        if (line.startswith("+++ b/") or line.startswith("--- a/")) and len(line) > 6
    }
    state_shaping_changed = any(path in STATE_SHAPING_FILES for path in changed)
    if not state_shaping_changed:
        pytest.skip("no state-shaping files changed relative to origin/main")

    marker = _marker_added_next_to_constant(diff)
    if base is None:
        # The W3 transition (or no comparable base): the switch PR must carry a
        # NO_STATE_CHANGE marker next to the constant.
        assert marker, (
            "state-shaping files changed without a version bump or a "
            "NO_STATE_CHANGE marker next to the constant"
        )
        return

    bumped = current != base
    assert bumped or marker, (
        "state-shaping files changed without bumping PROJECTION_SCHEMA_VERSION and "
        "without a NO_STATE_CHANGE marker. Bump the constant when restored state "
        "changes, or add a 'NO_STATE_CHANGE: <why>' line next to the constant when "
        "the change cannot alter restored state (see "
        "docs/operations/projection-schema-version.md)."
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


def test_state_shaping_file_list_exists():
    """Guard against typos in the watched list."""
    missing = [path for path in STATE_SHAPING_FILES if not (ROOT / path).exists()]
    assert not missing, f"state-shaping files missing from the repo: {missing}"
