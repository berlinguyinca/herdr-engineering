"""Shared helpers for the `ship` command tests: the recording `gh` stand-in (owner-approved), the CLI runner and
the real-bare-origin helpers."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from tests.ship.test_github_client import STAND_IN
from tests.ship.test_review import git

ROOT = Path(__file__).resolve().parents[2]


class Gh:
    def __init__(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        self.script = tmp_path / "gh-stand-in"
        self.script.write_text(STAND_IN.replace("__PY__", sys.executable).replace("'acme'", "'o'"))
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        self.state = tmp_path / "gh-state.json"
        self.state.write_text(
            json.dumps({"login": "dev", "statuses": {}, "prs": [], "comments": []})
        )
        self.log = tmp_path / "gh-log.jsonl"
        self.env = {"STAND_IN_STATE": str(self.state), "STAND_IN_LOG": str(self.log)}

    def calls(self) -> list[dict]:
        return (
            [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        )

    def data(self) -> dict:
        return json.loads(self.state.read_text())


def ship(
    repo: Path,
    claude: Path,
    gh: Gh,
    *extra: str,
    codex: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    argv = [
        sys.executable, "-m", "herdr_engineering.cli", "ship",
        "--claude-cmd", str(claude), "--gh-cmd", str(gh.script),
    ]  # fmt: skip
    if codex is not None:
        argv += ["--codex-cmd", str(codex)]
    return subprocess.run(
        argv + list(extra),
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT), **gh.env, **(env or {})},
    )


def origin_tip(repo: Path, branch: str = "feat/x") -> str:
    return git(repo.parent / "origin.git", "rev-parse", f"refs/heads/{branch}")
