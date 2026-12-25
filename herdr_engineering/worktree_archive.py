"""Keep what a finished worktree holds only on this disk before it is removed: its git-ignored files (a verified
``tar.gz``), its HEAD (a ``refs/worktree-archive/`` ref) and a manifest line with the command that restores both.

Nothing here reads file contents for anything but hashing and archiving, and no contents are ever logged."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import tarfile
import time
from fnmatch import fnmatchcase
from pathlib import Path
from typing import IO, Any

from .cleanup_command import REBUILDABLE, Refusal, _git, _is_junk, _status
from .scratch_safety import inspect_tree

# Dependency and tool caches: nobody's secrets live there, and they hold thousands of fixture keys.
_DEPENDENCY_DIRS = frozenset({".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis", "node_modules",
                              ".venv", "venv", "__pycache__", ".git"})
_SECRET = re.compile(r"(^\.env)|\.env$|\.(key|pem|p12|p8|mobileprovision|xcconfig|sqlite3?|db)$|secret|credential",
                     re.IGNORECASE)

# relative path -> (kind, sha256 of a file | target of a link | "")
Snapshot = dict[str, tuple[str, str]]


def archive_dir() -> Path:
    state = os.environ.get("HERDR_ENGINEERING_STATE") or str(Path.home() / ".local/share/herdr-engineering/state")
    return Path(state) / "worktree-archive"


def _raise(error: OSError) -> None:
    raise error


def _secrets_in(worktree: Path, directory: Path) -> list[str]:
    """Secret-looking files inside build output: they may be the only copy of a signing key."""
    found: list[str] = []
    for current, subdirs, files in os.walk(directory, onerror=_raise):
        subdirs[:] = [d for d in subdirs if d not in _DEPENDENCY_DIRS]
        found += [str((Path(current) / name).relative_to(worktree)) for name in files if _SECRET.search(name)]
    return found


def ignored_to_archive(worktree: Path, rebuildable: tuple[str, ...]) -> tuple[list[str], frozenset[str]]:
    """``(paths to archive, the subset that is not rebuildable)``. The second is what the removal check may
    excuse; rebuildable directories stay subject to its own nested-repository walk."""
    entries = _status(worktree, "--untracked-files=normal", "--ignored=matching")
    if entries is None:
        raise Refusal("status_failed", f"git status failed in {worktree}")
    patterns = (*REBUILDABLE, *rebuildable)
    items: list[str] = []
    foreign: list[str] = []
    for code, raw in entries:
        if code != "!!" or _is_junk(worktree, raw):
            continue
        entry = raw.rstrip("/")
        name = entry.rsplit("/", 1)[-1]
        full = worktree / entry
        is_dir = full.is_dir() and not full.is_symlink()
        if not any(fnmatchcase(name, pattern) for pattern in patterns):
            if is_dir and inspect_tree(full, accounting_only=True).repositories:
                raise Refusal("nested_repository", f"{full} contains a git repository")
            foreign.append(entry)
        elif is_dir:
            if name not in _DEPENDENCY_DIRS:
                items += _secrets_in(worktree, full)
        elif _SECRET.search(name):
            items.append(entry)
    return sorted({*items, *foreign}), frozenset(foreign)


def _digest(handle: IO[bytes]) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: handle.read(1 << 20), b""):
        digest.update(block)
    return digest.hexdigest()


def snapshot(worktree: Path, items: list[str]) -> Snapshot:
    """Every file, link and directory below ``items``. Sockets and fifos carry no data and are left out.
    Any unreadable entry raises: an archive that cannot be complete is not written."""
    found: Snapshot = {}

    def add(path: Path) -> None:
        relative = str(path.relative_to(worktree))
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            found[relative] = ("link", os.readlink(path))
        elif stat.S_ISDIR(mode):
            found[relative] = ("dir", "")
        elif stat.S_ISREG(mode):
            with path.open("rb") as handle:
                found[relative] = ("file", _digest(handle))

    for item in items:
        path = worktree / item
        add(path)
        if path.is_dir() and not path.is_symlink():
            for current, subdirs, files in os.walk(path, onerror=_raise):
                for name in (*subdirs, *files):
                    add(Path(current) / name)
    return found


def write_archive(worktree: Path, expected: Snapshot, handle: IO[bytes]) -> None:
    with tarfile.open(fileobj=handle, mode="w:gz", compresslevel=3, dereference=False) as tar:
        for name in sorted(expected):
            tar.add(worktree / name, arcname=name, recursive=False)


def verify_archive(archive: Path, expected: Snapshot) -> None:
    """The archive read back holds exactly ``expected``."""
    found: Snapshot = {}
    with tarfile.open(archive) as tar:
        for member in tar:
            if member.issym():
                found[member.name] = ("link", member.linkname)
            elif member.isdir():
                found[member.name] = ("dir", "")
            elif (handle := tar.extractfile(member)) is not None:
                with handle:
                    found[member.name] = ("file", _digest(handle))
    if found != expected:
        differs = sorted(name for name in {*found, *expected} if found.get(name) != expected.get(name))
        raise Refusal("archive_mismatch", f"{archive.name} differs from the worktree at {differs[:3]}")


def private_dir() -> Path:
    directory = archive_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)


def archive_path(name: str, head: str, now: float) -> Path:
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    return archive_dir() / f"{_safe_name(name)}-{head[:12]}-{stamp}.tar.gz"


def publish(part: Path, final: Path) -> None:
    """Move ``part`` to ``final`` without ever replacing an existing archive (``link`` is atomic and fails)."""
    try:
        os.link(part, final)
    except FileExistsError:
        raise Refusal("archive_exists", f"{final} already exists") from None
    part.unlink()


def _ref_name(name: str) -> str:
    """``name`` as one component of a ref. git forbids a leading dot, ``..``, and a trailing dot or ``.lock``."""
    safe = re.sub(r"\.{2,}", "-", _safe_name(name))
    if safe.startswith("."):
        safe = f"_{safe}"
    return f"{safe}_" if safe.endswith((".", ".lock")) else safe


def pin_head(common: Path, name: str, head: str) -> str:
    """A ref that keeps HEAD from being collected. An existing ref for another commit is never moved."""
    for ref in (f"refs/worktree-archive/{_ref_name(name)}",
                f"refs/worktree-archive/{_ref_name(name)}-{head[:12]}"):
        current = _git(common, "rev-parse", "--verify", "-q", ref).stdout.strip()
        if current == head:
            return ref
        if not current and _git(common, "update-ref", ref, head, "0" * len(head)).returncode == 0:
            return ref
    raise Refusal("ref_failed", f"cannot pin {head} under refs/worktree-archive/")


def restore_command(common: Path, worktree: Path, ref: str, archive: Path | None) -> str:
    command = (f"git --git-dir={shlex.quote(str(common))} worktree add --detach "
               f"{shlex.quote(str(worktree))} {shlex.quote(ref)}")
    if archive is not None:
        command += f" && tar -xzpf {shlex.quote(str(archive))} -C {shlex.quote(str(worktree))}"
    return command


def append_manifest(row: dict[str, Any]) -> bytes:
    """Append ``row`` and return the line written, for ``withdraw_manifest``."""
    line = (json.dumps(row) + "\n").encode()
    descriptor = os.open(private_dir() / "manifest.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return line


def withdraw_manifest(line: bytes) -> bool:
    """Drop ``line`` again if it is still the last one, and say whether it went (another run may have
    appended after it; then both stay)."""
    with (archive_dir() / "manifest.jsonl").open("r+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        start = handle.seek(0, os.SEEK_END) - len(line)
        handle.seek(max(start, 0))
        if handle.read() != line:
            return False
        handle.truncate(start)
        return True
