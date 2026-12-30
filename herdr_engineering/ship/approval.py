"""Local approval record, round counter and last-pushed SHA, kept inside the git common dir.

Nothing here is ever committed: the store is `<git-common-dir>/herdr-review`, shared by every
linked worktree of the repository. An approval counts only for its exact head commit.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_ROUNDS = 50
MAX_REGRESSION_ROUNDS = 3  # regression rounds on one branch before the review is called oscillating
MAX_UNCHANGED_ROUNDS = (
    4  # consecutive rounds raising one fingerprint before the fix is called not landing
)
GIT_TIMEOUT = 30


class ApprovalStoreError(RuntimeError):
    """The round counter or pushed-SHA data is unreadable; refusing to guess (a guess would reset the limit)."""


@dataclass(frozen=True)
class Approval:
    sha: str
    verdict: str
    reviewer: str
    round: int
    report_path: str
    base: str = ""  # the PR base the review ran against; empty in records from older versions


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
    )


def store_dir(repo: Path) -> Path:
    """`<git-common-dir>/herdr-review`; worktrees resolve to the same path. Does not create it."""
    done = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if done.returncode != 0:
        raise RuntimeError(f"not a git repository: {repo}: {done.stderr.strip()}")
    return Path(done.stdout.strip()) / "herdr-review"


@contextmanager
def _locked(repo: Path) -> Iterator[Path]:
    """Create the store and hold an exclusive lock for one read-modify-write."""
    store = store_dir(repo)
    store.mkdir(parents=True, exist_ok=True)
    with open(store / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield store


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
    """Lenient read for approval files: unreadable means no approval."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_state(path: Path) -> dict:
    """Strict read for rounds.json and pushed.json: absent is empty, corrupt raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ApprovalStoreError(f"{path} cannot be read ({exc})") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ApprovalStoreError(f"{path} is not valid JSON ({exc}); fix or delete it") from exc
    if not isinstance(data, dict):
        raise ApprovalStoreError(f"{path} must hold a JSON object; fix or delete it")
    return data


def _approval_path(repo: Path, sha: str) -> Path:
    if not sha or "/" in sha or "\\" in sha or sha.startswith("."):
        raise ValueError(f"not a commit SHA: {sha!r}")
    return store_dir(repo) / f"{sha}.json"


def revoke_approval(repo: Path, sha: str) -> None:
    """A later block must invalidate a cached approval for this commit on any base."""
    with _locked(repo):
        _approval_path(repo, sha).unlink(missing_ok=True)


def write_approval(repo: Path, a: Approval) -> None:
    path = _approval_path(repo, a.sha)
    with _locked(repo):
        _write_atomic(path, json.dumps(asdict(a), indent=2) + "\n")


def read_approval(repo: Path, sha: str) -> Approval | None:
    data = _read_json(_approval_path(repo, sha))
    try:
        found = Approval(
            sha=str(data["sha"]),
            verdict=str(data["verdict"]),
            reviewer=str(data["reviewer"]),
            round=int(data["round"]),
            report_path=str(data["report_path"]),
            base=str(data.get("base", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return found if found.sha == sha else None


def _creation_entry(repo: Path, branch: str) -> str | None:
    """Oldest reflog entry of the branch (sha and time); None when there is no reflog.

    Limits: a branch recreated at the same commit within the same second looks unchanged, and an
    expired or deleted reflog makes the key None, so the count then resets only on a clean approval.
    """
    done = _git(repo, "reflog", "show", "--format=%H %ct", f"refs/heads/{branch}")
    lines = [ln for ln in done.stdout.splitlines() if ln.strip()] if done.returncode == 0 else []
    return lines[-1] if lines else None


def _count(path: Path, branch: str, entry: dict) -> int:
    try:
        count = int(entry.get("count", 0))
    except (TypeError, ValueError) as exc:
        raise ApprovalStoreError(f"{path}: bad round count for {branch!r}") from exc
    if count < 0:
        raise ApprovalStoreError(f"{path}: negative round count for {branch!r}")
    return count


def _rounds_entry(repo: Path, branch: str, data: dict) -> dict:
    entry = data.get(branch)
    if entry is None:
        return {}
    if not isinstance(entry, dict):
        raise ApprovalStoreError(
            f"rounds.json: the entry for {branch!r} must be an object; fix or delete it"
        )
    created = _creation_entry(repo, branch)
    if created is not None and entry.get("created") not in (None, created):
        return {}  # branch deleted and recreated: a fresh count
    return entry


def rounds_used(repo: Path, branch: str) -> int:
    path = store_dir(repo) / "rounds.json"
    return _count(path, branch, _rounds_entry(repo, branch, _read_state(path)))


def _update[T](
    repo: Path, name: str, branch: str, make: Callable[[Path, dict], tuple[object, T]]
) -> T:
    """Locked read-modify-write of one branch's slot in `<store>/<name>`; returns make()'s result."""
    with _locked(repo) as store:
        path = store / name
        data = _read_state(path)
        value, result = make(path, data)
        if value is None:
            data.pop(branch, None)
        else:
            data[branch] = value
        _write_atomic(path, json.dumps(data, indent=2) + "\n")
        return result


def record_round(repo: Path, branch: str) -> int:
    def make(path: Path, data: dict) -> tuple[dict, int]:
        count = _count(path, branch, _rounds_entry(repo, branch, data)) + 1
        return {"count": count, "created": _creation_entry(repo, branch)}, count

    return _update(repo, "rounds.json", branch, make)


def reset_rounds(repo: Path, branch: str) -> None:
    _update(repo, "rounds.json", branch, lambda path, data: (None, None))


def read_pushed(repo: Path, branch: str) -> str | None:
    """The SHA last pushed to `branch`, or None. An entry is `{sha, created}`; a plain string (older stores) still
    reads. An entry made for an older branch of the same name (its creation reflog entry differs) is forgotten."""
    entry = _read_state(store_dir(repo) / "pushed.json").get(branch)
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict) or not isinstance(entry.get("sha"), str):
        return None
    created = _creation_entry(repo, branch)
    if created is not None and entry.get("created") not in (None, created):
        return None
    return entry["sha"]


def write_pushed(repo: Path, branch: str, sha: str) -> None:
    created = _creation_entry(repo, branch)
    _update(
        repo, "pushed.json", branch, lambda path, data: ({"sha": sha, "created": created}, None)
    )


def clear_pushed(repo: Path, branch: str) -> None:
    """Forget the last-pushed SHA of `branch` (its remote ref is gone)."""
    _update(repo, "pushed.json", branch, lambda path, data: (None, None))


_REGRESSION_PREFIX = re.compile(r"^\s*regression of round \d+\s*:\s*")
_LINE_REF = re.compile(r"\b(?:lines?|l)\s*\d+(?:\s*[-\u2013]\s*\d+)?|:\d+(?::\d+)?\b")


def fingerprint(file: str, why: str) -> str:
    """Stable id of a finding: sha256 of the normalized path and the lowercased, whitespace-collapsed text with line
    references and a leading `REGRESSION of round N:` removed, so a re-worded line number does not change it."""
    path = file.strip().replace("\\", "/").removeprefix("./")
    text = _REGRESSION_PREFIX.sub("", why.lower())
    text = " ".join(_LINE_REF.sub(" ", text).split())
    return hashlib.sha256(f"{path}\0{text}".encode()).hexdigest()[:16]


def _valid_entry(e: object) -> bool:
    return (
        isinstance(e, dict)
        and type(e.get("round")) is int
        and e["round"] >= 1
        and all(isinstance(e.get(k), str) for k in ("file", "fingerprint", "text"))
    )


def _ledger_entries(repo: Path, branch: str, data: dict) -> list[dict]:
    entry = data.get(branch)
    if entry is None:
        return []
    if not isinstance(entry, dict) or not isinstance(entry.get("entries", []), list):
        raise ApprovalStoreError(
            f"ledger.json: the entry for {branch!r} must be an object with a list; fix or delete it"
        )
    created = _creation_entry(repo, branch)
    if created is not None and entry.get("created") not in (None, created):
        return []  # branch deleted and recreated: a fresh ledger
    entries = entry.get("entries", [])
    for e in entries:
        if not _valid_entry(e):
            raise ApprovalStoreError(
                f"ledger.json: an entry for {branch!r} is malformed (needs an integer round >= 1 and string "
                "file, fingerprint and text); fix or delete it"
            )
    return list(entries)


def read_ledger(repo: Path, branch: str) -> list[dict]:
    """Every finding of earlier blocking rounds on `branch`: `{round, file, fingerprint, text}`, oldest first."""
    path = store_dir(repo) / "ledger.json"
    return _ledger_entries(repo, branch, _read_state(path))


def record_findings(repo: Path, branch: str, round_no: int, findings: Sequence[dict]) -> None:
    new = [
        {
            "round": round_no,
            "file": str(f["file"]),
            "fingerprint": fingerprint(str(f["file"]), str(f["why"])),
            "text": str(f["why"]),
        }
        for f in findings
    ]

    def make(path: Path, data: dict) -> tuple[dict, None]:
        entries = _ledger_entries(repo, branch, data)
        return {"created": _creation_entry(repo, branch), "entries": [*entries, *new]}, None

    _update(repo, "ledger.json", branch, make)


def reset_ledger(repo: Path, branch: str) -> None:
    _update(repo, "ledger.json", branch, lambda path, data: (None, None))


def _by_round(entries: Sequence[dict]) -> dict[int, set[str]]:
    """Fingerprints per round that has entries. A block round with no findings leaves no entry, so the analysis
    ignores it entirely: it is neither evidence that a finding was fixed nor a break in a streak. Rounds are
    compared by their position among the rounds that have entries, never by round-number arithmetic."""
    rounds: dict[int, set[str]] = {}
    for e in entries:
        rounds.setdefault(int(e["round"]), set()).add(str(e["fingerprint"]))
    return rounds


def regression_of(entries: Sequence[dict], new: set[str], round_no: int) -> int | None:
    """The earlier round whose fix the findings `new` of round `round_no` broke, or None. A finding is a
    regression when its latest earlier raise (round k) is followed by at least one round in which it was absent
    and it is raised again now. If the previous round still raised it, it is unfixed, not regressed."""
    seen = _by_round(entries)
    prior = sorted(r for r in seen if r < round_no)
    best: int | None = None
    for fp in new:
        raised = [i for i, r in enumerate(prior) if fp in seen[r]]
        if raised and raised[-1] < len(prior) - 1:
            best = max(best or 0, prior[raised[-1]])
    return best


def unchanged_streak(entries: Sequence[dict], round_no: int) -> int:
    """The longest run of consecutive rounds (with entries) ending at `round_no` that raised one same fingerprint."""
    seen = _by_round(entries)
    if round_no not in seen:
        return 0
    chain = [r for r in sorted(seen) if r <= round_no]
    longest = 0
    for fp in seen[round_no]:
        n = 0
        for r in reversed(chain):
            if fp not in seen[r]:
                break
            n += 1
        longest = max(longest, n)
    return longest


def regression_rounds(entries: Sequence[dict]) -> list[int]:
    """Rounds of this ledger that were themselves regressions (recomputed, so nothing extra is stored)."""
    seen = _by_round(entries)
    return [
        r for r in sorted(seen) if regression_of([e for e in entries if e["round"] < r], seen[r], r)
    ]


def oscillation(entries: Sequence[dict]) -> str | None:
    """Why the review is oscillating (regression rounds or a fix that is not landing), or None."""
    seen = _by_round(entries)
    if not seen:
        return None
    regressions = regression_rounds(entries)
    if len(regressions) >= MAX_REGRESSION_ROUNDS:
        return f"{len(regressions)} rounds undid what an earlier round fixed (rounds {', '.join(map(str, regressions))})"
    if unchanged_streak(entries, max(seen)) >= MAX_UNCHANGED_ROUNDS:
        return f"one finding came back unchanged in {MAX_UNCHANGED_ROUNDS} consecutive rounds (a fix is not landing)"
    return None
