"""Claude Code agent worktrees under .claude/worktrees/ must not dirty the checkout.

`herdr-eng fleet update` refuses to run while `git status --porcelain` prints anything, and
Claude Code puts subagent worktrees in `.claude/worktrees/` inside the repository.

These tests run in a throwaway repository that copies ONLY the committed `.gitignore`, with the developer's
own ignore sources disabled. `git check-ignore` also consults `core.excludesFile` (global) and
`.git/info/exclude`, both of which are machine-local: measured on this host, a global excludesFile ignoring
`.claude/` flipped the negative assertion below, and one ignoring `.claude/worktrees/` made the positive
assertion pass against a checkout that had no such rule at all. A test that reads developer configuration
can be green here and red in CI, or green when the fix is missing entirely.

The isolation is the explicit `-c core.excludesFile=` on every query plus a committed-copy `.gitignore` in a
fresh repository, which together outrank the global file: verified that a poisoned global excludesFile is
honoured for a bare `check-ignore` but not once that flag is passed. The query also runs with the inherited
`GIT_*` environment stripped, because `GIT_DIR` and `GIT_WORK_TREE` silently retarget `git -C` at another
repository -- measured: with those exported, a query against a clean repo returned "ignored".
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

COMMITTED_GITIGNORE = Path(__file__).resolve().parents[1] / ".gitignore"


def _hermetic_env(cwd: Path) -> dict[str, str]:
    """The environment for a query, with the inherited `GIT_*` variables dropped.

    `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE` retarget `git -C` at whatever repository they name, so a
    pytest run started inside a git hook can query a different checkout than the one the fixture built.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["HOME"] = str(cwd)
    return env


@pytest.fixture
def isolated_ignore(tmp_path: Path) -> Path:
    """A fresh repository holding a copy of the committed `.gitignore` and nothing else.

    `core.excludesFile` is cleared in the repository's own config and `.git/info/exclude` is written empty, so
    neither the global excludes nor the local exclude file can contribute a rule; `_ignored` additionally
    passes `-c core.excludesFile=` to outrank any global file for that one query.
    """
    repo = tmp_path / "repo"
    repo.mkdir()

    git = ["git", "-C", str(repo)]
    env = _hermetic_env(repo)
    subprocess.run(git + ["init", "-q", "-b", "main"], check=True, env=env)
    subprocess.run(
        git + ["config", "--unset-all", "core.excludesFile"],
        check=False,  # the key is absent by default; --unset-all on a missing key is an error
        env=env,
    )
    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("")
    (repo / ".gitignore").write_text(COMMITTED_GITIGNORE.read_text())
    return repo


def _ignored(isolated_ignore: Path, rel: str) -> bool:
    """Whether the committed rules alone ignore `rel`, with every machine-local ignore source disabled."""
    done = subprocess.run(
        [
            "git",
            "-c",
            "core.excludesFile=",
            "-C",
            str(isolated_ignore),
            "check-ignore",
            "-q",
            "--no-index",
            rel,
        ],
        env=_hermetic_env(isolated_ignore),
        check=False,
    )
    return done.returncode == 0


def test_agent_worktrees_are_ignored(isolated_ignore: Path) -> None:
    assert _ignored(isolated_ignore, ".claude/worktrees/agent-0123abcd/README.md")


def test_the_rest_of_dot_claude_is_not_hidden(isolated_ignore: Path) -> None:
    assert not _ignored(isolated_ignore, ".claude/settings.json")


def test_the_rule_comes_from_the_committed_gitignore(isolated_ignore: Path) -> None:
    """Guard against a false green: the assertion above must be satisfied by the committed `.gitignore`, not by
    leftover configuration. Delete the rule and the same query must stop ignoring the worktree directory."""
    assert _ignored(isolated_ignore, ".claude/worktrees/agent-0123abcd/README.md")
    without_rule = COMMITTED_GITIGNORE.read_text().replace(".claude/worktrees/", "")
    (isolated_ignore / ".gitignore").write_text(without_rule)
    assert not _ignored(isolated_ignore, ".claude/worktrees/agent-0123abcd/README.md")
