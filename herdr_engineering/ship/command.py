"""`herdr-eng ship`, review half: refuse unsafe states, run the local Opus review of the exact HEAD, record the round
or the approval, and write a report. Pushing and the PR are a later step; `gh` is accepted for it and unused here.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Sequence
from enum import IntEnum
from pathlib import Path
from typing import TextIO

from herdr_engineering.ship import approval, review

GIT_TIMEOUT = 30
GITHUB_URL = re.compile(r"github\.com[:/][^/\s]+/[^/\s]+")
CODEX_NOTE = "Codex fallback: Opus out of usage; this review was done by Codex."


class ShipExit(IntEnum):
    OK = 0
    REFUSED = 1
    FINDINGS = 2
    REVIEWER_FAILED = 3
    ROUND_LIMIT = 4
    PUBLISH_FAILED = 5


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
    )


def _branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _origin_head(repo: Path) -> str | None:
    """`origin/<default>` as `origin/HEAD` names it, or None."""
    done = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    ref = done.stdout.strip()
    return ref if done.returncode == 0 and "/" in ref else None


def _location(f: dict) -> str:
    return f"{f['file']}:{f['line']}" if f["line"] else str(f["file"])


def _default_branch(repo: Path) -> str | None:
    """`origin/HEAD`'s branch, else main or master when that one exists locally."""
    head = _origin_head(repo)
    if head:
        return head.split("/", 1)[1]
    for name in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}").returncode == 0:
            return name
    return None


def refusal(repo: Path) -> str | None:
    """Why `ship` must not run here, or None."""
    branch = _branch(repo)
    if branch == "HEAD":
        return "HEAD is detached; check out a work branch first"
    if branch == _default_branch(repo):
        return f"you are on the default branch ({branch}); work on a feature branch"
    if _git(repo, "status", "--porcelain").stdout.strip():
        return "the working tree has uncommitted changes; commit or discard them first"
    url = _git(repo, "config", "remote.origin.url").stdout.strip()
    if not GITHUB_URL.search(url):
        return "remote origin is not a GitHub remote"
    return None


def _base(repo: Path, base: str | None) -> str:
    if base:
        return base
    return _origin_head(repo) or "origin/main"


def _report(outcome: review.ReviewOutcome, branch: str, round_no: int) -> str:
    lines = [
        f"# Review of {outcome.head_sha}",
        "",
        f"- branch: {branch}",
        f"- verdict: {outcome.verdict}",
        f"- reviewer: {outcome.reviewer}",
        f"- round: {round_no}",
        f"- checked: {', '.join(outcome.checked) or 'nothing recorded'}",
        "",
    ]
    if outcome.reviewer == "codex-fallback":
        lines += [CODEX_NOTE, ""]
    if outcome.findings:
        lines.append("## Findings")
        for f in outcome.findings:
            lines.append(f"- [{f['severity']}/{f['category']}] {_location(f)}: {f['why']}")
            if f.get("evidence"):
                lines.append(f"  evidence: {f['evidence']}")
            if f.get("how_it_fails"):
                lines.append(f"  how it fails: {f['how_it_fails']}")
    else:
        lines.append("No findings.")
    return "\n".join(lines) + "\n"


def _write_report(repo: Path, sha: str, text: str) -> Path:
    path = approval.store_dir(repo) / "reports" / f"{sha}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_ship(
    repo: Path,
    *,
    wip: bool,
    base: str | None,
    claude: Sequence[str],
    codex: Sequence[str] | None,
    gh: Sequence[str],
    out: TextIO,
    err: TextIO | None = None,
) -> ShipExit:
    err = err or sys.stderr
    why = refusal(repo)
    if why:
        print(f"ship refused: {why}", file=err)
        return ShipExit.REFUSED
    branch = _branch(repo)
    if approval.rounds_used(repo, branch) >= approval.MAX_ROUNDS:
        print(
            f"ship stopped: {approval.MAX_ROUNDS} review rounds on {branch} found problems and none came back "
            "clean. The owner must be told; do not retry.",
            file=err,
        )
        return ShipExit.ROUND_LIMIT
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    try:
        outcome = review.review_commit(repo, sha, _base(repo, base), claude=claude, codex=codex)
    except review.ReviewerFailed as e:
        print(f"ship failed: the reviewer gave no verdict: {e}", file=err)
        return ShipExit.REVIEWER_FAILED
    if outcome.reviewer == "codex-fallback":
        print(CODEX_NOTE, file=out)
    round_no = approval.rounds_used(repo, branch) + 1
    report = _write_report(repo, sha, _report(outcome, branch, round_no))
    if outcome.verdict == "block":
        approval.record_round(repo, branch)
        print(f"Review of {sha}: {len(outcome.findings)} finding(s), round {round_no}.", file=out)
        for f in outcome.findings:
            print(f"- {_location(f)}: {f['why']}", file=out)
        print(f"Report: {report}", file=out)
        return ShipExit.FINDINGS
    approval.write_approval(
        repo, approval.Approval(sha, "approve", outcome.reviewer, round_no, str(report))
    )
    approval.reset_rounds(repo, branch)
    print(f"Review of {sha}: approved by {outcome.reviewer}.", file=out)
    print(f"Report: {report}", file=out)
    return ShipExit.OK
