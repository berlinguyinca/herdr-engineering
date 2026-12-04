"""The managed pre-push hook: an early warning that refuses a push of a SHA `herdr-eng ship` has not approved.

It is not enforcement (`git push --no-verify` skips it); CI's local-status check is. It fails open when
`herdr-eng` is not on PATH, and it chains to any hook that was there before."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from herdr_engineering.ship import approval
from herdr_engineering.ship.pipeline_config import Mode, PipelineConfigError, read_pipeline_config

HOOK_MARKER = "# herdr-ship pre-push (managed)"
CHAINED_NAME = "pre-push.herdr-chained"
WIP_ENV = "HERDR_SHIP_WIP"
ZERO_SHA = "0" * 40
GIT_TIMEOUT = 30
# `herdr-eng ship pre-push` exits with this code, and only this code, to veto a push. It differs from 1 (any crash)
# and 2 (argparse usage error), so a broken or stale install never blocks a push: the hook warns and lets it pass.
REFUSED_EXIT = 77
MAX_CHAINED = 99  # the hook script runs `.01` to `.99`

HOOK_SCRIPT = f"""#!/bin/sh
{HOOK_MARKER}
input=$(cat)
if command -v herdr-eng >/dev/null 2>&1; then
  printf '%s\\n' "$input" | herdr-eng ship pre-push "$@"
  rc=$?
  if [ "$rc" -eq {REFUSED_EXIT} ]; then exit 1; fi
  if [ "$rc" -ne 0 ]; then
    echo "herdr-ship pre-push: herdr-eng exited $rc; the early-warning check was skipped" >&2
  fi
fi
dir="$(dirname "$0")"
for chained in "$dir/{CHAINED_NAME}" "$dir/{CHAINED_NAME}".[0-9][0-9]; do
  if [ -x "$chained" ]; then
    printf '%s\\n' "$input" | "$chained" "$@" || exit $?
  fi
done
exit 0
"""


def _hooks_dir(repo: Path) -> Path:
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise RuntimeError(f"not a git repository: {repo}: {done.stderr.strip()}")
    return Path(done.stdout.strip()) / "hooks"


def _free_chained_slot(hooks: Path) -> Path:
    """The first free chained slot. The script only globs `.01` to `.99`, so past that we refuse rather than keep a
    hook that would never run. `os.path.lexists` counts a dangling symlink as taken."""
    slot = hooks / CHAINED_NAME
    n = 0
    while os.path.lexists(slot):
        n += 1
        if n > MAX_CHAINED:
            raise RuntimeError(f"too many chained pre-push hooks in {hooks}; remove some first")
        slot = hooks / f"{CHAINED_NAME}.{n:02d}"
    return slot


def install_pre_push(repo: Path) -> Literal["installed", "chained", "current"]:
    """Write `<git-common-dir>/hooks/pre-push`. A foreign hook is kept as `pre-push.herdr-chained` and still runs.
    Never touches `core.hooksPath`.
    A foreign hook is never destroyed: the first becomes `pre-push.herdr-chained`, later ones
    `pre-push.herdr-chained.01`, `.02`, ... and all run in that order. Git ignores a non-executable hook, so a
    foreign hook that is not executable is kept but, like before, does not run."""
    hooks = _hooks_dir(repo)
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "pre-push"
    result: Literal["installed", "chained", "current"] = "installed"
    if os.path.lexists(
        target
    ):  # a dangling symlink is a hook someone put there; writing through it would follow it
        existing = (
            "" if target.is_symlink() else target.read_text(encoding="utf-8", errors="replace")
        )
        if HOOK_MARKER in existing:
            if existing == HOOK_SCRIPT and target.stat().st_mode & 0o111:
                return "current"
        else:
            target.replace(_free_chained_slot(hooks))
            result = "chained"
    target.write_text(HOOK_SCRIPT, encoding="utf-8")
    target.chmod(0o755)
    return result


def check_push(repo: Path, stdin_lines: Iterable[str], env: Mapping[str, str]) -> str | None:
    """Why this push must stop, or None. `stdin_lines` are git's `<local ref> <local sha> <remote ref> <remote sha>`."""
    if env.get(WIP_ENV) == "1":
        return None
    try:
        config = read_pipeline_config(repo, "HEAD")
    except PipelineConfigError:
        return None  # cannot tell whether the repo is armed: fail open
    if config is None or config.mode != Mode.ON:
        return None  # switched to off or shadow later: the installed hook is disarmed, not removed
    for line in stdin_lines:
        parts = line.split()
        if len(parts) < 2 or set(parts[1]) == {"0"}:
            continue
        if len(parts) >= 3 and parts[2].startswith("refs/tags/"):
            continue  # only a push to a tag ref is skipped: a tag pushed onto a branch is checked
        # Only an early warning: the record's report file is not checked here; `ship` and CI do the real check.
        found = approval.read_approval(repo, parts[1])
        if found is None or found.verdict != "approve":
            return (
                f"{parts[1]} has no local review approval. Run `herdr-eng ship` "
                "(or `herdr-eng ship --wip` for work in progress) instead of pushing directly."
            )
    return None
