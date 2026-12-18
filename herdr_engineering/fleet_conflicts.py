"""Cross-session conflict detection for ``herdr-eng sweep conflicts``: agents that are about to step on each other.

Pure over the sweep document (panes plus the per-repo facts the probe collected: branch, ``files_changed`` =
``git diff --name-only origin/<default>...HEAD``, ``added_files``, ``head_sha``, PR base). No LLM, no network, nothing acts.
Only repositories with a live agent pane are in a sweep, so every conflict involves work that is happening now.

Kinds (closed enum):

- ``file_overlap``      two live panes in the same repository, on different branches, change some of the same files
- ``lockfile``          the same lockfile changed on two branches (it will conflict on merge; regenerate, never hand-merge)
- ``number_collision``  both branches added a numbered migration / schema file with the same number in the same directory
- ``same_branch``       one branch checked out in more than one worktree or on more than one host
- ``stacked_retarget``  an open PR whose base branch is gone or whose base PR merged: retarget to the default branch and rebase

Each conflict has a stable fingerprint, a size (overlapping files, colliding numbers, checkouts), and a fixed-template
suggestion for the people or agents involved. Ranked by size, then kind, then fingerprint.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations
from pathlib import PurePosixPath

LOCKFILES = frozenset({"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock", "Pipfile.lock", "Cargo.lock",
                       "go.sum", "Gemfile.lock", "composer.lock", "bun.lockb", "flake.lock", "gradle.lockfile", "packages.lock.json"})
_MIGRATION_DIRS = frozenset({"migrations", "migration", "migrate", "schema", "schemas", "versions", "alembic", "flyway"})
_NUMBERED = re.compile(r"^[Vv]?(\d{2,})(?:__|[_.-])")
SAMPLE = 5


class ConflictKind(StrEnum):
    FILE_OVERLAP = "file_overlap"
    LOCKFILE = "lockfile"
    NUMBER_COLLISION = "number_collision"
    SAME_BRANCH = "same_branch"
    STACKED_RETARGET = "stacked_retarget"


_KIND_ORDER = list(ConflictKind)


@dataclass(frozen=True)
class Conflict:
    kind: ConflictKind
    fingerprint: str
    family: str                       # display name of the repository
    hosts: frozenset[str]
    branches: tuple[str, ...]
    panes: tuple[str, ...]            # "host/pane"
    files: tuple[str, ...]            # a bounded sample
    size: int
    detail: str
    suggestion: str

    def to_dict(self) -> dict:
        return {"kind": str(self.kind), "fingerprint": self.fingerprint, "family": self.family, "hosts": sorted(self.hosts),
                "branches": list(self.branches), "panes": list(self.panes), "files": list(self.files), "size": self.size,
                "detail": self.detail, "suggestion": self.suggestion}

    @classmethod
    def from_dict(cls, d: dict) -> Conflict:
        return cls(ConflictKind(d["kind"]), d["fingerprint"], d["family"], frozenset(d["hosts"]), tuple(d["branches"]),
                   tuple(d["panes"]), tuple(d["files"]), int(d["size"]), d["detail"], d["suggestion"])


@dataclass(frozen=True)
class _Work:
    """One checkout with live panes."""
    host: str
    top: str
    branch: str | None
    family: str
    name: str
    panes: tuple[str, ...]
    files: frozenset[str]
    added: frozenset[str]
    repo: dict

    @property
    def label(self) -> str:
        return f"{self.host}:{self.branch}"


def family_of(repo: dict) -> str:
    """The repository identity: its origin URL (equal across hosts) or, without one, host plus the shared git dir."""
    url = (repo.get("origin_url") or "").strip().lower()
    if url:
        url = re.sub(r"^(?:ssh://)?git@([^:/]+)[:/]", r"\1/", url)
        url = re.sub(r"^[a-z+]+://", "", url)
        return re.sub(r"(?:\.git)?/*$", "", url)
    return f"{repo.get('host')}:{repo.get('common_dir') or repo.get('toplevel')}"


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:12]


def _works(doc: dict) -> list[_Work]:
    panes: dict[tuple[str, str], list[str]] = defaultdict(list)
    for p in doc.get("panes", []):
        if p.get("repo"):
            panes[(p["host"], p["repo"])].append(f"{p['host']}/{p['pane_id']}")
    out = []
    for r in doc.get("repos", []):
        live = panes.get((r["host"], r["toplevel"]))
        if not live:
            continue
        fam = family_of(r)
        out.append(_Work(r["host"], r["toplevel"], r.get("branch"), fam, fam.rsplit("/", 1)[-1].rsplit(":", 1)[-1] or fam,
                         tuple(sorted(live)), frozenset(r.get("files_changed") or ()), frozenset(r.get("added_files") or ()), r))
    return out


def _feature(w: _Work) -> bool:
    return bool(w.branch) and w.branch != w.repo.get("default_branch")


def _sample(files: list[str] | set[str] | frozenset[str]) -> tuple[str, ...]:
    return tuple(sorted(files)[:SAMPLE])


def _more(files: set[str] | frozenset[str]) -> str:
    extra = len(files) - SAMPLE
    return f" (+{extra} more)" if extra > 0 else ""


def migration_key(path: str) -> tuple[str, int] | None:
    """(directory, number) of a numbered migration/schema file, e.g. ``migrations/0044_x.sql`` -> (``migrations``, 44)."""
    p = PurePosixPath(path)
    m = _NUMBERED.match(p.name)
    if m is None or not (set(p.parent.parts) & _MIGRATION_DIRS):
        return None
    return str(p.parent), int(m.group(1))


def _pair_conflicts(a: _Work, b: _Work) -> list[Conflict]:
    out: list[Conflict] = []
    hosts, panes, branches = frozenset({a.host, b.host}), tuple(sorted({*a.panes, *b.panes})), tuple(sorted({a.label, b.label}))
    who = f"{a.label} and {b.label}"
    shared = a.files & b.files
    locks = {f for f in shared if PurePosixPath(f).name in LOCKFILES}
    plain = shared - locks
    if plain:
        out.append(Conflict(
            ConflictKind.FILE_OVERLAP, _digest("file_overlap", a.family, *sorted([a.label, b.label])), a.name, hosts, branches, panes,
            _sample(plain), len(plain), f"{who} change {len(plain)} of the same file(s): {', '.join(_sample(plain))}{_more(plain)}",
            f"coordinate: land one of {a.label} / {b.label} first and rebase the other, or split these files between the two agents"))
    if locks:
        out.append(Conflict(
            ConflictKind.LOCKFILE, _digest("lockfile", a.family, *sorted([a.label, b.label])), a.name, hosts, branches, panes,
            _sample(locks), len(locks), f"{who} both change {', '.join(sorted(locks))}",
            "the second branch to merge should regenerate the lockfile after rebasing (never hand-merge it)"))
    ka = {k: f for f in a.added if (k := migration_key(f))}
    kb = {k: f for f in b.added if (k := migration_key(f))}
    clash = sorted(set(ka) & set(kb))
    if clash:
        names = [f"{ka[k]} vs {kb[k]}" if ka[k] != kb[k] else ka[k] for k in clash]
        out.append(Conflict(
            ConflictKind.NUMBER_COLLISION, _digest("number_collision", a.family, *sorted([a.label, b.label])), a.name, hosts, branches,
            panes, tuple(sorted({ka[k] for k in clash} | {kb[k] for k in clash}))[:SAMPLE], len(clash),
            f"{who} both add migration/schema number(s) {', '.join(str(k[1]) for k in clash)}: {'; '.join(names[:SAMPLE])}",
            "renumber the later branch's migration to the next free number after the other lands, and re-run its migrations"))
    return out


def _same_branch(works: list[_Work]) -> list[Conflict]:
    groups: dict[tuple[str, str], list[_Work]] = defaultdict(list)
    for w in works:
        if _feature(w):
            groups[(w.family, w.branch or "")].append(w)
    out = []
    for (fam, branch), ws in sorted(groups.items()):
        if len(ws) < 2:
            continue
        where = [f"{w.host}:{w.top}" for w in sorted(ws, key=lambda w: (w.host, w.top))]
        out.append(Conflict(
            ConflictKind.SAME_BRANCH, _digest("same_branch", fam, branch), ws[0].name, frozenset(w.host for w in ws), (branch,),
            tuple(sorted(p for w in ws for p in w.panes)), (), len(ws),
            f"branch {branch} is checked out in {len(ws)} places: {', '.join(where)}",
            "keep one checkout as the owner of this branch; the others should rebase from it or switch to their own branch"))
    return out


def _stacked(works: list[_Work]) -> list[Conflict]:
    merged_branches = {(w.family, w.branch) for w in works if (w.repo.get("pr") or {}).get("state") == "MERGED" and w.branch}
    out = []
    for w in works:
        pr = w.repo.get("pr") or {}
        base, default = pr.get("base"), w.repo.get("default_branch")
        if pr.get("state") != "OPEN" or not base or base == default:
            continue
        gone, base_merged = bool(pr.get("base_gone")), (w.family, base) in merged_branches
        if not (gone or base_merged):
            continue
        why = f"its base branch {base} no longer exists on origin" if gone else f"the PR of its base branch {base} was merged"
        out.append(Conflict(
            ConflictKind.STACKED_RETARGET, _digest("stacked_retarget", w.family, w.label), w.name, frozenset({w.host}), (w.label,),
            w.panes, (), max(1, w.repo.get("ahead_default") or 1), f"PR #{pr.get('number')} on {w.label} is stacked: {why}",
            f"retarget PR #{pr.get('number')} to {default} and rebase {w.branch} onto origin/{default}"))
    return out


def find_conflicts(doc: dict) -> list[Conflict]:
    """Every conflict among the live work in ``doc``, ranked: biggest overlap first."""
    works = _works(doc)
    found: dict[str, Conflict] = {}
    by_family: dict[str, list[_Work]] = defaultdict(list)
    for w in works:
        by_family[w.family].append(w)
    for ws in by_family.values():
        feats = [w for w in ws if _feature(w)]
        for a, b in combinations(sorted(feats, key=lambda w: (w.host, w.top)), 2):
            if a.branch == b.branch:
                continue                                     # the same branch twice is SAME_BRANCH, not a divergence
            for c in _pair_conflicts(a, b):
                found.setdefault(c.fingerprint, c)
    for c in [*_same_branch(works), *_stacked(works)]:
        found.setdefault(c.fingerprint, c)
    return sorted(found.values(), key=lambda c: (-c.size, _KIND_ORDER.index(c.kind), c.fingerprint))


def render_conflicts(conflicts: list[Conflict]) -> str:
    if not conflicts:
        return "conflicts: none between live panes"
    lines: list[str] = []
    for fam in sorted({c.family for c in conflicts}):
        lines.append(f"{fam}")
        for c in (c for c in conflicts if c.family == fam):
            lines.append(f"  [{c.kind.value}] size {c.size}  {c.detail}")
            lines.append(f"      panes: {', '.join(c.panes)}")
            lines.append(f"      suggest: {c.suggestion}")
    lines.append(f"\n{len(conflicts)} conflict(s), biggest first (advice only; nothing was changed)")
    return "\n".join(lines)
