"""``disk_hygiene.finished_roots``: reap finished linked worktrees that are DIRECT children of a directory the
user listed (for example ``~/IdeaProjects``), in the ``worktrees`` job only.

The list grants nothing else: these directories are not agent roots, ``herdr-eng cleanup`` still refuses them,
and main checkouts and deeper directories are never touched. A worktree goes only when it is clean, unlocked,
in the middle of nothing, used by no process, idle for ``max(worktree_ttl_days, 3)`` days, has no open (or
unknown) PR, and its HEAD is reachable from a branch or PR head that ``origin`` advertises now. Ignored files
that are not rebuildable are archived first (``worktree_archive``); any doubt or failure keeps the worktree."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .cleanup_command import (
    Refusal,
    _git,
    _not_in_use,
    checked_path,
    is_dirty,
    remove_worktree,
    worktree_facts,
)
from .scratch_safety import hidden_index_reason
from .worktree_archive import (
    Snapshot,
    append_manifest,
    archive_path,
    ignored_to_archive,
    pin_head,
    private_dir,
    publish,
    restore_command,
    snapshot,
    verify_archive,
    withdraw_manifest,
    write_archive,
)

MIN_IDLE_DAYS = 3.0
LS_REMOTE_TIMEOUT = 60
# Also rebuildable here (and only here): archiving these would cost gigabytes for nothing.
_ALSO_REBUILDABLE = (".angular", "DerivedData", ".dd", ".dd-device", ".nyc_output", ".bloop", ".metals",
                     ".scala-build", ".bsp", ".hypothesis", ".eslintcache", "go.work.sum", "next-env.d.ts",
                     "coverage.json", "*.pyc", "*.tsbuildinfo")
_IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                "sequencer", "BISECT_LOG")

# (worktree, branch, head) -> True: an open PR; False: none; None: unknown
OpenPrLookup = Callable[[Path, str, str], "bool | None"]


def gh_open_pr(worktree: Path, branch: str, head: str) -> bool | None:
    """Any open PR for this branch (whatever its head is now) or containing this commit, from a real ``gh``."""
    if shutil.which("gh") is None:
        return None
    queries = [["--search", f"{head} is:pr"], *([["--head", branch]] if branch else [])]
    for query in queries:
        try:
            proc = subprocess.run(["gh", "pr", "list", "--state", "open", *query, "--json", "number",
                                   "--limit", "1"], cwd=worktree, capture_output=True, text=True,
                                  timeout=45, check=False, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
            if proc.returncode != 0:
                return None
            found = json.loads(proc.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        if not isinstance(found, list):
            return None
        if found:
            return True
    return False


def _real(path: str | Path) -> Path:
    return Path(os.path.realpath(Path(path).expanduser()))


def is_direct_child(path: Path, roots: Iterable[str]) -> bool:
    return _real(path.parent) in {_real(root) for root in roots}


def _linked_children(roots: Iterable[str]) -> list[tuple[Path, Path]]:
    """``(root, child)`` for every real directory directly in a root that has a ``.git`` FILE. A ``.git``
    directory is a main checkout; symlinks are never followed."""
    found: dict[Path, Path] = {}
    for root in roots:
        base = _real(root)
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False) and os.path.isfile(os.path.join(entry.path, ".git")):
                found.setdefault(Path(entry.path), base)
    return [(root, child) for child, root in sorted(found.items())]


def _advertised(common: Path, cache: dict[Path, list[str] | None]) -> list[str]:
    if common not in cache:
        cache[common] = None  # a remote that hangs is not asked again for the next worktree
        try:
            listing = _git(common, "ls-remote", "origin", "refs/heads/*", "refs/pull/*/head",
                           timeout=LS_REMOTE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Refusal("remote_unreachable", f"{common}: origin did not answer in time") from None
        cache[common] = ([line.split()[0] for line in listing.stdout.splitlines() if line.strip()]
                         if listing.returncode == 0 else None)
    tips = cache[common]
    if tips is None:
        raise Refusal("remote_unreachable", f"{common}: origin cannot be listed")
    return tips


def _on_remote(worktree: Path, head: str, tips: list[str]) -> bool:
    """HEAD is an ancestor of (or is) something advertised. Tips that were never fetched cannot be walked
    and are ignored, which only ever keeps more."""
    if head in tips:
        return True
    if not tips:
        return False
    outside = _git(worktree, "rev-list", "--ignore-missing", "--max-count=1", head, "--not", *tips)
    return outside.returncode == 0 and not outside.stdout.strip()


def _refuse_state(worktree: Path, gitdir: Path) -> None:
    if (gitdir / "locked").exists():
        raise Refusal("locked", f"{worktree} is locked")
    if any((gitdir / name).exists() for name in _IN_PROGRESS):
        raise Refusal("operation_in_progress", f"{worktree}: merge, rebase, cherry-pick or bisect in progress")
    if (gitdir / "modules").exists():  # `git worktree remove` refuses these, after we would have archived
        raise Refusal("submodules", f"{worktree} has initialised submodules")


def _refuse_changed(worktree: Path, items: list[str], expected: Snapshot, extra: tuple[str, ...]) -> None:
    if ignored_to_archive(worktree, extra)[0] != items or snapshot(worktree, items) != expected:
        raise Refusal("changed", f"{worktree}: ignored files changed since they were archived")


def _last_check(worktree: Path, head: str, items: list[str], expected: Snapshot, extra: tuple[str, ...]) -> None:
    """Right before git deletes anything. The comparison can take minutes, so HEAD and use are checked after it."""
    _refuse_changed(worktree, items, expected, extra)
    if _git(worktree, "rev-parse", "HEAD").stdout.strip() != head:
        raise Refusal("changed", f"{worktree}: HEAD moved since it was inspected")
    _not_in_use(worktree)


def _archive(worktree: Path, items: list[str], final: Path,
             recheck: Callable[[], None], extra: tuple[str, ...]) -> Snapshot:
    """Write, read back, and publish ``final``; anything that changed meanwhile leaves no archive behind."""
    directory = private_dir()
    descriptor, name = tempfile.mkstemp(dir=directory, suffix=".part")  # mode 0600
    part = Path(name)
    try:
        expected: Snapshot = snapshot(worktree, items)
        with os.fdopen(descriptor, "wb") as handle:
            write_archive(worktree, expected, handle)
        verify_archive(part, expected)
        recheck()
        _refuse_changed(worktree, items, expected, extra)
        publish(part, final)
        return expected
    finally:
        part.unlink(missing_ok=True)


def _intact(worktree: Path, items: list[str], expected: Snapshot) -> bool:
    """Nothing was deleted: tracked files and everything archived are still there (False if unreadable)."""
    try:
        return ((worktree / ".git").is_file() and not is_dirty(worktree)
                and snapshot(worktree, items) == expected)
    except (OSError, Refusal, subprocess.SubprocessError):
        return False


def _reap_one(root: Path, path: Path, row: dict[str, Any], *, idle_seconds: float, extra: tuple[str, ...],
              dry_run: bool, now: float, open_pr: OpenPrLookup,
              advertised: dict[Path, list[str] | None]) -> None:
    from .disk_hygiene import last_activity
    path = checked_path(path, [root])
    facts = worktree_facts(path)
    head, common = facts["head"], Path(facts["common"])
    row["branch"] = facts["branch"]
    _refuse_state(path, Path(_git(path, "rev-parse", "--absolute-git-dir").stdout.strip()))
    if now - last_activity(path) < idle_seconds:
        raise Refusal("recent_activity", f"{path} was used recently")
    if is_dirty(path):
        raise Refusal("dirty", f"{path} has uncommitted or untracked changes")
    if reason := hidden_index_reason(path):
        raise Refusal("hidden_index_state", f"{path}: {reason}")
    if not head or not _on_remote(path, head, _advertised(common, advertised)):
        raise Refusal("not_on_remote", f"{path}: HEAD is on no branch or PR head that origin advertises")
    state = open_pr(path, facts["branch"], head)
    if state is not False:
        raise Refusal("pr_open" if state else "pr_unknown", f"{path}: open or unknown PR")
    items, foreign = ignored_to_archive(path, extra)

    def remove(dry: bool, before_removal: Callable[[], None] | None = None) -> None:
        # every check of `cleanup --scope worktree`; HEAD being on the remote was established above
        remove_worktree(path, dry_run=dry, merged_ok=True, pr_head=head, rebuildable=extra,
                        excused=foreign, prechecked=facts, before_removal=before_removal)

    remove(True)  # all local checks, including processes, before any work
    row["archived_entries"] = len(items)
    if dry_run:
        row.update(action="would_remove", reason="finished")
        return
    final = archive_path(path.name, head, now) if items else None
    expected: Snapshot = {}
    if final is not None:
        expected = _archive(path, items, final, lambda: remove(True), extra)
    line: bytes | None = None
    deleting = False

    def last_check() -> None:
        nonlocal deleting
        _last_check(path, head, items, expected, extra)
        deleting = True

    try:
        ref = pin_head(common, path.name, head)
        line = append_manifest({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "path": str(path),
                                "branch": facts["branch"], "head": head, "repo": str(common), "ref": ref,
                                "archive": str(final or ""), "items": items,
                                "restore": restore_command(common, path, ref, final)})
        remove(False, last_check)
    except Exception:
        # Kept with nothing lost: drop this run's copy, or a persistent refusal adds one every hour.
        # Once git has deleted anything, the archive may be the only copy, so it and its line stay.
        if not deleting or _intact(path, items, expected):
            if (line is None or withdraw_manifest(line)) and final is not None:
                final.unlink(missing_ok=True)
        raise
    row.update(action="removed", reason="finished")


def reap_finished(roots: Iterable[str], *, ttl_days: float, rebuildable: tuple[str, ...], dry_run: bool,
                  now: float, only_repos: list[Path], open_pr: OpenPrLookup = gh_open_pr) -> list[dict[str, Any]]:
    """Report entries ``{"repo": ..., "worktrees": [...]}``, shaped like the agent-root reaper's.
    ``only_repos`` (``--repo``) restricts the sweep to their worktrees."""
    idle_seconds = max(ttl_days, MIN_IDLE_DAYS) * 86400
    extra = (*rebuildable, *_ALSO_REBUILDABLE)
    wanted: set[Path] = set()
    for repo in only_repos:
        common = _git(Path(repo), "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common.returncode == 0:
            wanted.add(_real(common.stdout.strip()))
    advertised: dict[Path, list[str] | None] = {}
    repos: dict[str, dict[str, Any]] = {}
    for root, path in _linked_children(roots):
        failure = ""
        try:
            common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            common, failure = "", str(exc)  # one hanging or broken child must not end the sweep; reported below
        if only_repos and (not common or _real(common) not in wanted):
            continue
        entry = repos.setdefault(common, {"repo": common, "finished_root": True, "worktrees": []})
        if failure:
            entry["error"] = failure  # git could not run, as in the agent-root reaper's entries
        row: dict[str, Any] = {"path": str(path)}
        entry["worktrees"].append(row)
        try:
            _reap_one(root, path, row, idle_seconds=idle_seconds, extra=extra, dry_run=dry_run, now=now,
                      open_pr=open_pr, advertised=advertised)
        except Refusal as exc:
            row.update(action="kept", reason=exc.code)
        except subprocess.TimeoutExpired:
            row.update(action="kept", reason="timeout")
        except (OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
            row.update(action="kept", reason=f"error: {exc}")
    return list(repos.values())
