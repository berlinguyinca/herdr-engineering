"""Local approval record, round counter and last-pushed SHA, kept inside the git common dir.

Nothing here is ever committed: the store is `<git-common-dir>/herdr-review`, shared by every
linked worktree of the repository. An approval counts only for its exact head commit.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_ROUNDS = 5
GIT_TIMEOUT = 30


@dataclass(frozen=True)
class Approval:
    sha: str
    verdict: str
    reviewer: str
    round: int
    report_path: str


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
    )


def store_dir(repo: Path) -> Path:
    """`<git-common-dir>/herdr-review`, created on demand; worktrees resolve to the same path."""
    done = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if done.returncode != 0:
        raise RuntimeError(f"not a git repository: {repo}: {done.stderr.strip()}")
    path = Path(done.stdout.strip()) / "herdr-review"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _approval_path(repo: Path, sha: str) -> Path:
    if not sha or "/" in sha or "\\" in sha or sha.startswith("."):
        raise ValueError(f"not a commit SHA: {sha!r}")
    return store_dir(repo) / f"{sha}.json"


def write_approval(repo: Path, a: Approval) -> None:
    _write_atomic(_approval_path(repo, a.sha), json.dumps(asdict(a), indent=2) + "\n")


def read_approval(repo: Path, sha: str) -> Approval | None:
    data = _read_json(_approval_path(repo, sha))
    try:
        found = Approval(
            sha=str(data["sha"]),
            verdict=str(data["verdict"]),
            reviewer=str(data["reviewer"]),
            round=int(data["round"]),
            report_path=str(data["report_path"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return found if found.sha == sha else None


def _creation_entry(repo: Path, branch: str) -> str | None:
    """Oldest reflog entry of the branch (sha and time); None when there is no reflog."""
    done = _git(repo, "reflog", "show", "--format=%H %ct", f"refs/heads/{branch}")
    lines = [ln for ln in done.stdout.splitlines() if ln.strip()] if done.returncode == 0 else []
    return lines[-1] if lines else None


def _rounds_entry(repo: Path, branch: str) -> dict:
    entry = _read_json(store_dir(repo) / "rounds.json").get(branch)
    if not isinstance(entry, dict):
        return {}
    created = _creation_entry(repo, branch)
    if created is not None and entry.get("created") not in (None, created):
        return {}  # branch deleted and recreated: a fresh count
    return entry


def rounds_used(repo: Path, branch: str) -> int:
    return int(_rounds_entry(repo, branch).get("count", 0))


def _save_rounds(repo: Path, branch: str, count: int | None) -> None:
    path = store_dir(repo) / "rounds.json"
    data = _read_json(path)
    if count is None:
        data.pop(branch, None)
    else:
        data[branch] = {"count": count, "created": _creation_entry(repo, branch)}
    _write_atomic(path, json.dumps(data, indent=2) + "\n")


def record_round(repo: Path, branch: str) -> int:
    count = rounds_used(repo, branch) + 1
    _save_rounds(repo, branch, count)
    return count


def reset_rounds(repo: Path, branch: str) -> None:
    _save_rounds(repo, branch, None)


def read_pushed(repo: Path, branch: str) -> str | None:
    sha = _read_json(store_dir(repo) / "pushed.json").get(branch)
    return sha if isinstance(sha, str) else None


def write_pushed(repo: Path, branch: str, sha: str) -> None:
    path = store_dir(repo) / "pushed.json"
    data = _read_json(path)
    data[branch] = sha
    _write_atomic(path, json.dumps(data, indent=2) + "\n")
