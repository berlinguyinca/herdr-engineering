"""One real `claude` through review_commit: checks that real output parses. Needs a logged-in `claude` on PATH."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.ship.review import review_commit

pytestmark = pytest.mark.integration


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()


@pytest.mark.skipif(shutil.which("claude") is None, reason="claude is not installed")
def test_real_claude_reviews_a_trivial_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "greet.py").write_text('def greet() -> str:\n    return "hello"\n')
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feat/x")
    (repo / "greet.py").write_text('def greet() -> str:\n    return "hello, world"\n')
    git(repo, "add", ".")
    git(
        repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", "greet the world"
    )
    sha = git(repo, "rev-parse", "HEAD")
    out = review_commit(repo, sha, "main", codex=None, time_cap_s=600)
    assert out.head_sha == sha and out.reviewer == "opus"
    assert out.verdict in (
        "approve",
        "block",
    )  # the answer parsed under the strict schema, for this exact commit
    assert (out.verdict == "approve") == (not out.findings)
