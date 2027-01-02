"""Export only reviewed Claude backups. Never read unrelated working-tree files."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .checkpoint_claude import Targets
from .checkpoint_files import MAX_FILE_BYTES, Unrestorable, digest
from .session_publication import _found, _redact, _secret_path

MODE = "file_snapshot"
MAX_FILES = 256
MAX_BYTES = 30_000_000
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CHANGED = "This snapshot has changed. Your files were left in place."


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    data: dict[str, bytes]
    absent: list[str]
    skipped: dict[str, str]
    digests: dict[str, str]

    def preview(self) -> dict:
        return {"files": sorted(self.data), "absent": self.absent, "skipped_files": self.skipped}

    def seal(self) -> str:
        return _hash([self.preview(), self.digests])


def _safe(name: str) -> bool:
    parts = name.split("/")
    return (
        name.isprintable()
        and len(name.encode()) <= 1024
        and len(parts) <= 16
        and all(part and part not in {".", ".."} and part.lower() != ".git" for part in parts)
        and not _secret_path(name)
        and _redact(name) == name
    )


def prepare(targets: Targets, *, checked: dict[bytes, str | None] | None = None) -> Snapshot:
    """Only share checks of immutable bytes within this review. None denotes excluded content."""
    if len(targets.files) + len(targets.skipped) > MAX_FILES:
        raise Unrestorable("Too many historical files for a snapshot.")
    checked = {} if checked is None else checked
    data: dict[str, bytes] = {}
    digests: dict[str, str] = {}
    skipped = {_redact(name): why for name, why in targets.skipped.items()}
    absent = []
    size = 0
    for name, content in sorted(targets.files.items()):
        if not _safe(name):
            skipped[_redact(name)] = "Unsafe or sensitive filename."
        elif content is None:
            absent.append(name)
        else:
            if content not in checked:
                checked[content] = (
                    None if len(content) > MAX_FILE_BYTES or _found(content) else digest(content)
                )
            fingerprint = checked[content]
            if fingerprint is None:
                skipped[name] = "Historical content is too large or may contain a secret."
                continue
            data[name] = content
            digests[name] = fingerprint
            size += len(content)
            if size > MAX_BYTES:
                raise Unrestorable("No bounded set of historical files is available.")
    if not data:
        raise Unrestorable("No bounded set of historical files is available.")
    return Snapshot(data, absent, skipped, digests)


def _write(directory: int, parts: list[str], content: bytes) -> None:
    first, *tail = parts
    if tail:
        try:
            os.mkdir(first, 0o700, dir_fd=directory)
        except FileExistsError:
            pass
        child = os.open(first, _DIR, dir_fd=directory)
        try:
            _write(child, tail, content)
            os.fsync(child)
        finally:
            os.close(child)
        return
    fd = os.open(
        first, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _manifest(directory: int) -> str:
    """Include identity, modes, names and contents, including unexpected empty directories."""
    entries: dict[str, tuple[int, int, int] | tuple[int, int, int, str | None]] = {}
    total = 0

    def walk(fd: int, prefix: str, depth: int) -> None:
        nonlocal total
        meta = os.fstat(fd)
        if depth > 16 or stat.S_IMODE(meta.st_mode) != 0o700 or meta.st_uid != os.getuid():
            raise Unrestorable(_CHANGED)
        entries[prefix] = (meta.st_dev, meta.st_ino, meta.st_mtime_ns)
        for name in os.listdir(fd):
            if len(entries) > MAX_FILES * 17:
                raise Unrestorable(_CHANGED)
            path = prefix + name
            item = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(item.st_mode):
                child = os.open(name, _DIR, dir_fd=fd)
                try:
                    walk(child, path + "/", depth + 1)
                finally:
                    os.close(child)
                continue
            if not stat.S_ISREG(item.st_mode):
                raise Unrestorable(_CHANGED)
            with os.fdopen(
                os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
            ) as stream:
                before = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_nlink != 1
                    or before.st_uid != os.getuid()
                    or stat.S_IMODE(before.st_mode) != 0o600
                    or before.st_size > MAX_FILE_BYTES
                ):
                    raise Unrestorable(_CHANGED)
                content = stream.read(MAX_FILE_BYTES + 1)
                total += len(content)
                if (
                    total > MAX_BYTES
                    or len(content) != before.st_size
                    or os.fstat(stream.fileno()).st_mtime_ns != before.st_mtime_ns
                ):
                    raise Unrestorable(_CHANGED)
                entries[path] = (before.st_dev, before.st_ino, before.st_mtime_ns, digest(content))

    walk(directory, "", 0)
    return _hash(entries)


def export(folder: Path, snapshot: Snapshot) -> str:
    """The operation already has its own private, server-named journal directory."""
    parent = os.open(folder, _DIR)
    try:
        os.mkdir("files", 0o700, dir_fd=parent)
        directory = os.open("files", _DIR, dir_fd=parent)
        try:
            for name, content in snapshot.data.items():
                if not _safe(name):
                    raise Unrestorable("Invalid historical path.")
                _write(directory, name.split("/"), content)
            os.fsync(directory)
            os.fsync(parent)
            return _manifest(directory)
        finally:
            os.close(directory)
    finally:
        os.close(parent)


@contextmanager
def _directory(parent: int | None, name: str) -> Iterator[int]:
    fd = os.open(name, _DIR, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Unrestorable(_CHANGED)
        yield fd
    finally:
        os.close(fd)


def _source_absent(parent: int) -> bool:
    try:
        os.stat("files", dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def _verified_archive(parent: int, manifest: str) -> bool:
    """A rename can finish before the operation journal is updated."""
    if not _source_absent(parent):
        return False
    with _directory(parent, "archive") as archive_fd:
        if os.listdir(archive_fd) != ["files"]:
            return False
        with _directory(archive_fd, "files") as saved:
            return _manifest(saved) == manifest and _source_absent(parent)


def archived(folder: Path, manifest: str) -> bool:
    try:
        with _directory(None, str(folder)) as parent:
            return _verified_archive(parent, manifest)
    except (OSError, Unrestorable):
        return False


def untouched(folder: Path, manifest: str) -> bool:
    try:
        with _directory(None, str(folder)) as parent:
            with _directory(parent, "files") as source:
                if _manifest(source) != manifest:
                    return False
            try:
                with _directory(parent, "archive") as target:
                    return not os.listdir(target)
            except FileNotFoundError:
                return True
    except (OSError, Unrestorable):
        return False


def _move_exclusive(parent: int, target: int) -> None:
    """The POSIX rename fallback would replace an empty directory created after validation."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = getattr(libc, "renameatx_np", None), 4  # RENAME_EXCL
    elif sys.platform == "linux":
        rename, flag = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise Unrestorable("This host cannot atomically archive without replacing a destination.")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, b"files", target, b"files", flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def archive(folder: Path, manifest: str) -> Path:
    """Finish an interrupted move or archive an intact export. Never replace existing files."""
    result = folder / "archive" / "files"
    with _directory(None, str(folder)) as parent:
        if _verified_archive(parent, manifest):
            return result
        with _directory(parent, "files") as source:
            if _manifest(source) != manifest:
                raise Unrestorable(_CHANGED)
            try:
                os.mkdir("archive", 0o700, dir_fd=parent)
            except FileExistsError:
                pass  # a previous attempt may have left a private reservation
            with _directory(parent, "archive") as target:
                if os.listdir(target) or not os.path.samestat(
                    os.fstat(source), os.stat("files", dir_fd=parent, follow_symlinks=False)
                ):
                    raise Unrestorable(_CHANGED)
                _move_exclusive(parent, target)
                os.fsync(target)
                os.fsync(parent)
                if not _verified_archive(parent, manifest):
                    raise Unrestorable(
                        "The archive changed during the move. Inspect the retained files manually."
                    )
    return result
