"""Export only reviewed Claude backups. Never read unrelated working-tree files."""

from __future__ import annotations

import hashlib
import json
import os
import stat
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

    def preview(self) -> dict:
        return {"files": sorted(self.data), "absent": self.absent, "skipped_files": self.skipped}

    def seal(self) -> str:
        return _hash([self.preview(), {k: digest(v) for k, v in self.data.items()}])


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


def prepare(targets: Targets) -> Snapshot:
    data: dict[str, bytes] = {}
    skipped = {_redact(name): why for name, why in targets.skipped.items()}
    absent = []
    size = 0
    if len(targets.files) + len(skipped) > MAX_FILES:
        raise Unrestorable("Too many historical files for a snapshot.")
    for name, content in sorted(targets.files.items()):
        if not _safe(name):
            skipped[_redact(name)] = "Unsafe or sensitive filename."
        elif content is None:
            absent.append(name)
        elif len(content) > MAX_FILE_BYTES or _found(content):
            skipped[name] = "Historical content is too large or may contain a secret."
        else:
            data[name] = content
            size += len(content)
    if not data or size > MAX_BYTES:
        raise Unrestorable("No bounded set of historical files is available.")
    return Snapshot(data, absent, skipped)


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


def untouched(folder: Path, manifest: str) -> bool:
    try:
        fd = os.open(folder / "files", _DIR)
        try:
            return _manifest(fd) == manifest
        finally:
            os.close(fd)
    except (OSError, Unrestorable):
        return False


def archive(folder: Path, manifest: str) -> Path:
    """Only move an intact export, into a newly reserved private directory. Never delete anything."""
    parent = os.open(folder, _DIR)
    try:
        source = os.open("files", _DIR, dir_fd=parent)
        try:
            if _manifest(source) != manifest:
                raise Unrestorable(_CHANGED)
            os.mkdir("archive", 0o700, dir_fd=parent)
            target = os.open("archive", _DIR, dir_fd=parent)
            try:
                if not os.path.samestat(
                    os.fstat(source), os.stat("files", dir_fd=parent, follow_symlinks=False)
                ):
                    raise Unrestorable(_CHANGED)
                os.rename("files", "files", src_dir_fd=parent, dst_dir_fd=target)
                os.fsync(target)
                os.fsync(parent)
                if _manifest(source) != manifest:
                    raise Unrestorable(
                        "An edit arrived during archiving. The archive retains it. Check the snapshot manually."
                    )
            finally:
                os.close(target)
        finally:
            os.close(source)
    finally:
        os.close(parent)
    return folder / "archive" / "files"
