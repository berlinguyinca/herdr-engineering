"""W3 guard: PROJECTION_SCHEMA_VERSION must move with state-shaping changes, or carry a NO_STATE_CHANGE marker.

The projection checkpoint identity is the explicit PROJECTION_SCHEMA_VERSION
constant (docs/operations/projection-schema-version.md). The old
code_fingerprint() hashed every control_plane module plus cli.py, host_policy.py
and llm_session_id.py, so ANY change to code that shapes restored checkpoint
state invalidated the checkpoint. The new identity is a constant and this guard
is the only thing that forces a bump.

The watched set is DERIVED, not hand-kept: the transitive closure of imports
of the projection machinery and repo.py (AST walk), plus the parent-package
modules folded into restored state and the redaction module whose rules
rewrite stored text. A drift test (test_watch_set_covers_import_closure)
compares the walker against an independently written second walker; the two
must agree, so a walker bug cannot pass silently.

Rules (same PR):
  * watched module changed + version unchanged + no marker -> FAIL
  * version bumped -> PASS
  * NO_STATE_CHANGE marker added next to the constant in the same diff -> PASS

The marker must be an added line in projection_checkpoint.py within 10 lines of
the PROJECTION_SCHEMA_VERSION constant, so rewording an unrelated marker or a
string literal containing the token elsewhere does not pass. The guard skips
when there is no origin/main ref to compare against (shallow/single-branch
checkouts); CI runs a full clone.
"""

import ast
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
CP = ROOT / "herdr_engineering" / "control_plane"
CHECKPOINT = CP / "projection_checkpoint.py"

# Seeds for the import closure: the projection machinery and the repo that
# builds restored state. Everything they (transitively) import inside
# control_plane is watched.
CLOSURE_SEEDS = [
    "projection_checkpoint",
    "projection_recovery",
    "projection_refresh",
    "projection_store",
    "projection_history",
    "projection_replay",
    "recovery_checkpoint",
    "bridge",
    "repo",
]

# Parent-package modules folded into restored state (the old hash covered them).
EXTRA_WATCHED = [
    "host_policy",
    "llm_session_id",
    "cli",
]

# Modules inside control_plane that are watched explicitly (outside the closure
# seeds): redaction rules rewrite stored text in the inspector capsule; the
# inspector replay snapshot treats a rule change as SnapshotStale.
EXTRA_WATCHED_CP = [
    "redact",
]

def _module_names(tree):
    """control_plane submodule targets of every import in a parsed module.

    Import forms followed:
      * `from .mod import x` (level 1, plain module) -> the module `mod`
      * `from . import mod`  (level 1, node.module None) -> each name in names
      * `from .sub.mod import x` -> the top package `sub` is walked; `mod`
        itself is never queued as a name
      * `import herdr_engineering.control_plane.mod` -> `mod`
      * `from herdr_engineering.control_plane import mod` -> `mod`
      * `from herdr_engineering.control_plane.mod import x` -> `mod`
    Parent-package imports (level >= 2) are covered by EXTRA_WATCHED.
    """
    targets = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                if node.module:
                    # plain module name, or dotted: only the first segment is
                    # a control_plane submodule; the rest are imported symbols
                    # and must not be queued.
                    targets.append(node.module.split(".")[0])
                else:
                    # `from . import a, b` — names are submodules of this package
                    for alias in node.names:
                        targets.append(alias.name)
            elif node.module == "herdr_engineering.control_plane":
                # `from herdr_engineering.control_plane import mod`
                for alias in node.names:
                    targets.append(alias.name)
            elif node.module and node.module.startswith("herdr_engineering.control_plane."):
                # `from herdr_engineering.control_plane.mod import x`
                targets.append(node.module.split(".")[-1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("herdr_engineering.control_plane."):
                    targets.append(alias.name.split(".")[-1])
    return targets


def _import_closure():
    """Transitive closure of relative imports over control_plane modules."""
    seen = set()
    queue = list(CLOSURE_SEEDS)
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        path = CP / f"{name}.py"
        if not path.exists():
            continue
        seen.add(name)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for target in _module_names(tree):
            queue.append(target)
    return seen


def _watched_paths():
    paths = {f"herdr_engineering/control_plane/{name}.py" for name in _import_closure()}
    paths |= {f"herdr_engineering/control_plane/{name}.py" for name in EXTRA_WATCHED_CP}
    paths |= {f"herdr_engineering/{name}.py" for name in EXTRA_WATCHED}
    return sorted(paths)


STATE_SHAPING_FILES = _watched_paths()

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
    # Extract the post-prefix path from each +++/--- header line. The prefix is
    # "+++ b/" or "--- a/" (6 characters); slicing at 3 instead left a leading
    # space and the "b/"/"a/" marker, so no extracted path ever matched the
    # watched set and the guard silently skipped every change.
    changed = {
        line[6:]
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


def test_watch_set_covers_import_closure():
    """The watched closure is a real transitive closure of control_plane imports.

    An independently written second walker (different structure, written here
    rather than reusing _module_names/_import_closure) computes the expected
    closure; the two must agree. If the walker misses an import form, the
    closures disagree and this test fails — the list cannot drift silently.
    """
    # Independent BFS written inline, deliberately not sharing helpers with the
    # walker under test.
    expected = set()
    queue = list(CLOSURE_SEEDS)
    while queue:
        name = queue.pop()
        if name in expected:
            continue
        path = CP / f"{name}.py"
        if not path.exists():
            continue
        expected.add(name)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1 and node.module:
                    queue.append(node.module.split(".")[0])
                elif node.level == 1 and not node.module:
                    queue.extend(alias.name for alias in node.names)
                elif node.module and node.module.startswith("herdr_engineering.control_plane"):
                    rest = node.module.split(".")[-1]
                    if rest != "control_plane":
                        queue.append(rest)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("herdr_engineering.control_plane."):
                        queue.append(alias.name.split(".")[-1])
    reached = _import_closure()
    assert expected == reached, (
        f"walker disagrees with the independent closure; "
        f"missed: {sorted(expected - reached)}, extra: {sorted(reached - expected)}"
    )


def test_state_shaping_file_list_exists():
    """Guard against typos in the watched list."""
    missing = [path for path in STATE_SHAPING_FILES if not (ROOT / path).exists()]
    assert not missing, f"state-shaping files missing from the repo: {missing}"
