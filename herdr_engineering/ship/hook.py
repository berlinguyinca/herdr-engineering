"""The managed pre-push hook: an early warning that refuses a push of a SHA `herdr-eng ship` has not approved.

It is not enforcement (`git push --no-verify` skips it); CI's local-status check is. It fails open when
`herdr-eng` is not on PATH, and it chains to any hook that was there before."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from herdr_engineering.ship import approval

HOOK_MARKER = "# herdr-ship pre-push (managed)"
CHAINED_NAME = "pre-push.herdr-chained"
WIP_ENV = "HERDR_SHIP_WIP"
ZERO_SHA = "0" * 40
GIT_TIMEOUT = 30

HOOK_SCRIPT = f"""#!/bin/sh
{HOOK_MARKER}
input=$(cat)
if command -v herdr-eng >/dev/null 2>&1; then
  printf '%s\\n' "$input" | herdr-eng ship pre-push "$@" || exit $?
fi
chained="$(dirname "$0")/{CHAINED_NAME}"
if [ -x "$chained" ]; then
  printf '%s\\n' "$input" | "$chained" "$@" || exit $?
fi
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


def install_pre_push(repo: Path) -> Literal["installed", "chained", "current"]:
    """Write `<git-common-dir>/hooks/pre-push`. A foreign hook is kept as `pre-push.herdr-chained` and still runs.
    Never touches `core.hooksPath`."""
    hooks = _hooks_dir(repo)
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "pre-push"
    result: Literal["installed", "chained", "current"] = "installed"
    if target.exists():
        existing = target.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER in existing:
            if existing == HOOK_SCRIPT and target.stat().st_mode & 0o111:
                return "current"
        else:
            target.replace(hooks / CHAINED_NAME)
            result = "chained"
    target.write_text(HOOK_SCRIPT, encoding="utf-8")
    target.chmod(0o755)
    return result


def check_push(repo: Path, stdin_lines: Iterable[str], env: Mapping[str, str]) -> str | None:
    """Why this push must stop, or None. `stdin_lines` are git's `<local ref> <local sha> <remote ref> <remote sha>`."""
    if env.get(WIP_ENV) == "1":
        return None
    for line in stdin_lines:
        parts = line.split()
        if len(parts) < 2 or set(parts[1]) == {"0"}:
            continue
        found = approval.read_approval(repo, parts[1])
        if found is None or found.verdict != "approve":
            return (
                f"{parts[1]} has no local review approval. Run `herdr-eng ship` "
                "(or `herdr-eng ship --wip` for work in progress) instead of pushing directly."
            )
    return None
