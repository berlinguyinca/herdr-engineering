"""A real git world for the sweep action tests: a bare origin, clones, and the probe's own facts about them.

No mocks: ``probe`` runs the shipped probe's ``inspect_repo`` over real repositories; ``gh`` is the only thing it cannot ask,
so a PR is attached with ``with_pr`` from text shaped exactly like ``gh pr list --json`` output and read by the real parser.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from herdr_engineering import fleet_sweep_probe as probe_mod

GIT = shutil.which("git")


def git(cwd, *args, check=True) -> str:
    done = subprocess.run([GIT, "-C", str(cwd), "-c", "commit.gpgsign=false", *args], check=check, capture_output=True, text=True)
    return done.stdout.strip()


class World:
    def __init__(self, root: Path):
        self.root = root
        self.origin = root / "o.git"
        subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        seed = self.clone("seed")
        self.commit(seed, "README", "hi")
        git(seed, "push", "-q", "origin", "main")

    def clone(self, name: str, branch: str | None = None) -> Path:
        path = self.root / name
        subprocess.run([GIT, "clone", "-q", str(self.origin), str(path)], check=True, capture_output=True)
        git(path, "checkout", "-q", "-B", "main")
        if (self.origin / "refs" / "heads" / "main").exists():
            git(path, "reset", "-q", "--hard", "origin/main", check=False)
        if branch:
            git(path, "checkout", "-q", "-b", branch)
        return path

    def commit(self, path: Path, filename: str, content: str = "x", msg: str = "c") -> None:
        target = Path(path) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        git(path, "add", filename)
        git(path, "commit", "-q", "-m", msg)

    def publish(self, path: Path, branch: str | None = None) -> None:
        git(path, "push", "-q", "-u", "origin", branch or git(path, "rev-parse", "--abbrev-ref", "HEAD"))

    def land(self, path: Path) -> None:
        """Merge the checked-out branch into origin/main (fast-forward, as a squash-less merge would) and fetch."""
        branch = git(path, "rev-parse", "--abbrev-ref", "HEAD")
        git(path, "push", "-q", "origin", f"{branch}:main")
        git(path, "fetch", "-q", "origin")


@pytest.fixture
def world(tmp_path, monkeypatch):
    for k, v in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.invalid", "HOME": str(tmp_path / "home")}.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "home").mkdir()
    return World(tmp_path / "w")


def probe(path: Path, host: str = "local") -> dict:
    """What the sweep probe reports for ``path`` (real git; ``gh`` is skipped)."""
    facts = probe_mod.inspect_repo(os.path.realpath(path), {"fetch": False, "gh": False}, dict(os.environ))
    return dict(facts, host=host, squash_merge_artifact=False)


GH_MERGED = json.dumps([{"number": 12, "state": "MERGED", "isDraft": False, "mergeStateStatus": "UNKNOWN", "statusCheckRollup": [],
                         "baseRefName": "main", "headRefOid": "HEADSHA"}])


def with_pr(repo: dict, state: str = "MERGED", *, number: int = 12, base: str = "main", head_sha: str | None = None,
            base_gone: bool = False) -> dict:
    text = json.dumps([{"number": number, "state": state, "isDraft": False, "mergeStateStatus": "CLEAN", "statusCheckRollup": [],
                        "baseRefName": base, "headRefOid": head_sha or repo["head_sha"]}])
    pr = probe_mod.parse_pr_list(text)
    pr["base_gone"] = base_gone
    return dict(repo, pr=pr, gh_state="ok")


def pane_for(path: Path, *, host: str = "local", pane_id: str = "w1:p1", status: str = "idle", handoff: str | None = None,
             focused: bool | None = False) -> dict:
    return {"host": host, "agent": "claude", "status": status, "cwd": str(path), "title": "t", "label": "", "pane_id": pane_id,
            "session_id": None, "handoff_id": handoff, "focused": focused, "repo_state": "repo", "repo": os.path.realpath(path),
            "flags": [], "hint": "", "tail_file": None, "tail_lines": 0}
