"""Claude Code agent worktrees under .claude/worktrees/ must not dirty the checkout.

`herdr-eng fleet update` refuses to run while `git status --porcelain` prints anything, and
Claude Code puts subagent worktrees in `.claude/worktrees/` inside the repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ignored(rel: str) -> bool:
    done = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", rel],
        check=False,
    )
    return done.returncode == 0


def test_agent_worktrees_are_ignored() -> None:
    assert _ignored(".claude/worktrees/agent-0123abcd/README.md")


def test_the_rest_of_dot_claude_is_not_hidden() -> None:
    assert not _ignored(".claude/settings.json")
