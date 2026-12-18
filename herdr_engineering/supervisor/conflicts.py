"""Dedupe and conflict detection: agent panes that would trample each other's work, from read-only git facts about each
pane's directory (`git --no-optional-locks`). Nothing here changes anything; a conflict carries a RECOMMENDATION only.

Detected: (a) two or more agent panes in one worktree; (b) panes on one repo and branch from different checkouts;
(c) a pane whose branch differs from the branch its session recorded (a shared-worktree branch mix-up); (d) panes in
different worktrees of one repo with overlapping uncommitted files."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..side_pane.ci_fetch import repo_slug
from .models import LOCAL_MACHINE, PaneRef

WORKTREE_ROOT = Path("~/.local/share/worktrees")
PROTECTED = frozenset({"main", "master"})
MAX_FILES_SHOWN = 8
_GIT_S = 8.0


class ConflictKind(StrEnum):
    SAME_WORKTREE = "same_worktree"
    SAME_BRANCH = "same_branch_other_checkout"
    BRANCH_MISMATCH = "branch_mismatch"
    DIRTY_OVERLAP = "dirty_overlap"


class ConflictAction(StrEnum):
    SERIALIZE = "serialize"  # one pane works, the other waits for it to finish
    SEPARATE_WORKTREE = "separate_worktree"  # move one pane to its own worktree under ~/.local/share/worktrees
    ESCALATE = "escalate"  # a human decides


@dataclass(frozen=True)
class PaneGit:
    pane: str
    status: str
    cwd: str
    toplevel: str
    common_dir: str
    remote_slug: str | None
    branch: str | None
    recorded_branch: str | None
    dirty: frozenset[str]


@dataclass(frozen=True)
class Conflict:
    kind: ConflictKind
    panes: tuple[str, ...]
    where: str
    detail: str
    recommendation: ConflictAction
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "panes": list(self.panes), "where": self.where, "detail": self.detail,
                "recommendation": self.recommendation.value, "files": list(self.files)}


def _git(cwd: str, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], capture_output=True, text=True,
                              timeout=_GIT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def pane_git(pane: PaneRef, recorded_branch: str | None = None) -> PaneGit | None:
    """Git facts for the directory a pane works in (its foreground directory, else its cwd); None when it is not a
    local git checkout."""
    cwd = pane.foreground_cwd or pane.cwd
    if pane.machine != LOCAL_MACHINE or not cwd or not Path(cwd).is_dir():
        return None
    top = _git(cwd, "rev-parse", "--show-toplevel")
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not top or not common:
        return None
    branch = (_git(cwd, "branch", "--show-current") or "").strip() or None
    remote = (_git(cwd, "remote", "get-url", "origin") or "").strip()
    status = _git(cwd, "status", "--porcelain", "--untracked-files=no") or ""
    dirty = frozenset(line[3:].split(" -> ")[-1].strip() for line in status.splitlines() if len(line) > 3)
    return PaneGit(pane.key, pane.status, cwd, str(Path(top.strip()).resolve()), str(Path(common.strip()).resolve()),
                   repo_slug(remote) if remote else None, branch, recorded_branch, dirty)


def _working(group: Sequence[PaneGit]) -> int:
    return sum(p.status == "working" for p in group)


def _label(group: Sequence[PaneGit]) -> tuple[str, ...]:
    return tuple(sorted(p.pane for p in group))


def _same_worktree(facts: Sequence[PaneGit]) -> list[Conflict]:
    out = []
    by_top: dict[str, list[PaneGit]] = {}
    for p in facts:
        by_top.setdefault(p.toplevel, []).append(p)
    for top, group in by_top.items():
        if len(group) < 2:
            continue
        busy = _working(group)
        action = ConflictAction.SEPARATE_WORKTREE if busy >= 2 else ConflictAction.SERIALIZE
        out.append(Conflict(ConflictKind.SAME_WORKTREE, _label(group), top,
                            f"{len(group)} agent panes share one worktree ({busy} working)", action))
    return out


def _same_branch(facts: Sequence[PaneGit]) -> list[Conflict]:
    out = []
    groups: dict[tuple[str, str], list[PaneGit]] = {}
    for p in facts:
        if p.branch and p.branch not in PROTECTED:
            groups.setdefault((p.remote_slug or p.common_dir, p.branch), []).append(p)
    for (repo, branch), group in groups.items():
        if len({p.toplevel for p in group}) < 2:
            continue
        action = ConflictAction.SERIALIZE if _working(group) <= 1 else ConflictAction.ESCALATE
        out.append(Conflict(ConflictKind.SAME_BRANCH, _label(group), f"{repo}@{branch}",
                            f"{len({p.toplevel for p in group})} checkouts of one branch: their commits will diverge",
                            action))
    return out


def _mismatch(facts: Sequence[PaneGit]) -> list[Conflict]:
    out = []
    shared = {p.toplevel for p in facts if sum(q.toplevel == p.toplevel for q in facts) > 1}
    for p in facts:
        if p.branch and p.recorded_branch and p.branch != p.recorded_branch:
            action = ConflictAction.SEPARATE_WORKTREE if p.toplevel in shared else ConflictAction.ESCALATE
            out.append(Conflict(ConflictKind.BRANCH_MISMATCH, (p.pane,), p.toplevel,
                                f"session recorded branch {p.recorded_branch}, the checkout is on {p.branch}"
                                + (" and another pane shares this worktree" if p.toplevel in shared else ""), action))
    return out


def _dirty_overlap(facts: Sequence[PaneGit]) -> list[Conflict]:
    out = []
    seen: set[tuple[str, str]] = set()
    for i, a in enumerate(facts):
        for b in facts[i + 1:]:
            if a.common_dir != b.common_dir or a.toplevel == b.toplevel:
                continue
            overlap = sorted(a.dirty & b.dirty)
            if overlap and (key := tuple(sorted((a.pane, b.pane)))) not in seen:
                seen.add(key)
                out.append(Conflict(ConflictKind.DIRTY_OVERLAP, key, a.common_dir,
                                    f"{len(overlap)} uncommitted file(s) changed in two worktrees of one repo",
                                    ConflictAction.SERIALIZE, tuple(overlap[:MAX_FILES_SHOWN])))
    return out


def detect_conflicts(facts: Sequence[PaneGit]) -> list[Conflict]:
    return [*_same_worktree(facts), *_same_branch(facts), *_mismatch(facts), *_dirty_overlap(facts)]


def scan_conflicts(panes: Sequence[PaneRef], recorded_branches: dict[str, str | None] | None = None) -> list[Conflict]:
    recorded = recorded_branches or {}
    facts = []
    for pane in panes:
        got = pane_git(pane, recorded.get(pane.key))
        if got is not None:
            facts.append(got)
    return detect_conflicts(facts)


def render_conflicts(conflicts: Sequence[dict[str, Any]]) -> list[str]:
    lines = []
    for c in conflicts:
        target = f" (under {WORKTREE_ROOT})" if c["recommendation"] == ConflictAction.SEPARATE_WORKTREE else ""
        files = f" files: {', '.join(c['files'])}" if c["files"] else ""
        lines.append(f"- {c['kind']} {', '.join(c['panes'])} in {c['where']}: {c['detail']} | recommend "
                     f"{c['recommendation']}{target} (nothing is changed){files}")
    return lines
