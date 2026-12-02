from __future__ import annotations

from pathlib import Path

import pytest

from tests.ship.shiphelp import Gh
from tests.ship.test_review import commit, git


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit(path, "a.txt")
    git(path, "remote", "add", "origin", "https://github.com/o/r.git")
    git(path, "config", f"url.{bare}.insteadOf", "https://github.com/o/r.git")
    git(path, "push", "-q", "origin", "main")
    git(path, "fetch", "-q", "origin")
    git(path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(path, "checkout", "-q", "-b", "feat/x")
    commit(path, "b.txt")
    return path


@pytest.fixture
def gh(tmp_path: Path) -> Gh:
    return Gh(tmp_path / "gh-dir")
