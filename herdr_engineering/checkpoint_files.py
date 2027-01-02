"""Write earlier file contents back into a checkout without losing the present ones.

Only the named files are touched: never git's branch, index, stash or objects. Before anything is written, the present content
of every target is saved to a private folder, so ``apply(root, saved(folder), ...)`` brings it back. Folders are opened one by
one without following symlinks, so no path leaves the checkout.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import stat
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 5 * 1024 * 1024
_SECRET = (
    ".env",
    ".envrc",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "*credential*",
    "*secret*",
    "*token*.json",
    "*.tfstate*",
)
# Whatever lies under them: those publication counts, and folders named for secrets, whose files need not say so.
_SECRET_FOLDERS = frozenset({".ssh", ".aws", "secrets", ".secrets"})


class Unrestorable(Exception):
    """What a person may read: why this cannot be done. Nothing was changed."""


class ApplyFailed(Exception):
    def __init__(self, reason: str, left: list[str] | None = None) -> None:
        super().__init__(reason)
        self.left = left or []  # files that could not be, or must not be, put back
        self.rolled_back = not self.left


def digest(content: bytes | None) -> str | None:
    return None if content is None else hashlib.sha256(content).hexdigest()


def git_env() -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }


def _ask_ignored(root: Path, names: list[str]) -> set[str] | None:
    """Which of ``names`` git ignores; None when it cannot say (a path inside a submodule makes it give up on all)."""
    done = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "check-ignore", "-z", "--stdin"],
        cwd=root,
        env=git_env(),
        input=b"".join(os.fsencode(n) + b"\0" for n in names),
        capture_output=True,
        timeout=10,
        check=False,
    )
    if done.returncode not in (0, 1):
        return None
    return {os.fsdecode(n) for n in done.stdout.split(b"\0") if n}


def _ignored(root: Path, names: list[str]) -> dict[str, str]:
    """Of ``names`` those git ignores or cannot judge, each with the reason. One it cannot judge does not stop the others."""
    unjudged = "git cannot say whether it is ignored"
    if not names:
        return {}
    try:
        if (found := _ask_ignored(root, names)) is not None:
            return dict.fromkeys(found, "ignored by git")
        out = {}
        for name in names:
            if (one := _ask_ignored(root, [name])) is None or one:
                out[name] = unjudged if one is None else "ignored by git"
    except (OSError, subprocess.SubprocessError):
        return dict.fromkeys(names, unjudged)
    return out


def _parts(name: str) -> tuple[str, ...]:
    path = PurePosixPath(name)
    if (
        not name
        or "\0" in name
        or path.is_absolute()
        or ".." in path.parts
        or any(p.lower() == ".git" for p in path.parts)
    ):
        raise Unrestorable(f"{name!r} is not a file of the checkout.")
    return path.parts


def refused(root: Path, names: Iterable[str]) -> dict[str, str]:
    """Of ``names`` (relative to ``root``, or absolute) those that are never read or written, each with the reason."""
    out: dict[str, str] = {}
    rest = []
    for name in names:
        if name.startswith("/") or ".." in PurePosixPath(name).parts:
            out[name] = "outside the checkout"
            continue
        try:
            parts = _parts(name)
        except Unrestorable:
            out[name] = "git's own files"
            continue
        try:
            if reason := _unfit(root, name, parts):
                out[name] = reason
            else:
                rest.append(name)
        except (
            OSError,
            ValueError,
        ):  # a name the file system does not take, a folder that may not be entered
            out[name] = "cannot be read"
    out.update(_ignored(root, rest))
    return out


def _unfit(root: Path, name: str, parts: tuple[str, ...]) -> str | None:
    """Why this file of the checkout is never read or written, from its name and what is there now."""
    os.fsencode(name)
    lowered = parts[-1].lower()
    if any(PurePosixPath(lowered).match(pattern) for pattern in _SECRET) or _SECRET_FOLDERS & {
        p.lower() for p in parts[:-1]
    }:
        return "may hold a secret"
    if any(root.joinpath(*parts[:i]).is_symlink() for i in range(1, len(parts) + 1)):
        return "a symbolic link"
    if any((root.joinpath(*parts[:i]) / ".git").exists() for i in range(1, len(parts))):
        return "in another git repository (a submodule or a nested one)"
    path = root / name
    if any(root.joinpath(*parts[:i]).is_file() for i in range(1, len(parts))):
        return "a folder of its path is now a file"
    if path.exists() and not path.is_file():
        return "not a regular file"
    if path.is_file() and path.stat().st_size > MAX_FILE_BYTES:
        return "too large"
    if path.is_file() and not os.access(path, os.R_OK):
        return "cannot be read"
    return None


@contextmanager
def _folder(root: Path, parts: tuple[str, ...], make: bool) -> Iterator[int | None]:
    """The folder that holds ``parts[-1]``, opened without following any symlink; None when it does not exist."""
    held = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            try:
                below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=held)
            except FileNotFoundError:
                if not make:
                    yield None
                    return
                os.mkdir(part, dir_fd=held)
                below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=held)
            os.close(held)
            held = below
        yield held
    finally:
        os.close(held)


def read(root: Path, name: str) -> tuple[bytes, int] | None:
    """The content and mode of a file of the checkout, None when there is none."""
    parts = _parts(name)
    with _folder(root, parts, False) as folder:
        if folder is None:
            return None
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode):
                raise OSError(errno.EINVAL, "not a regular file")
            data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise OSError(errno.EFBIG, "file too large")
    return data, stat.S_IMODE(meta.st_mode)


def _write(root: Path, name: str, data: bytes | None, mode: int | None) -> None:
    parts = _parts(name)
    with _folder(root, parts, data is not None) as folder:
        if folder is None:
            return
        if data is None:
            try:
                os.unlink(parts[-1], dir_fd=folder)
            except FileNotFoundError:
                pass
            return
        temporary = f".herdr-restore-{secrets.token_hex(8)}"
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=folder
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                if mode is not None:
                    os.fchmod(stream.fileno(), mode)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, parts[-1], src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=folder)
            except FileNotFoundError:
                pass
            raise


def private_write(path: Path, data: bytes) -> None:
    """Replace ``path`` with a file only its owner can read, durably."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def saved(folder: Path) -> dict[str, tuple[bytes, int] | None]:
    """What ``apply`` saved there, as targets for ``apply``."""
    listed = json.loads((folder / "manifest.json").read_bytes())
    return {
        row["path"]: None
        if row["blob"] is None
        else ((folder / row["blob"]).read_bytes(), row["mode"])
        for row in listed
    }


def put_back(
    root: Path, before: dict[str, tuple[bytes, int] | None], wrote: dict[str, bytes | None]
) -> list[str]:
    """Return each file of ``wrote`` to ``before``, but only where it still holds what was written there.

    What someone else wrote there since is never overwritten. Returns the names that therefore, or because of a failure, were
    left as they are.
    """
    left = []
    for name, written in reversed(wrote.items()):
        earlier = before[name]
        content = earlier[0] if earlier else None
        try:
            found = read(root, name)
            present = found[0] if found else None
            if present == content:
                continue
            if present != written:
                left.append(name)
                continue
            mode = found[1] if found else earlier[1] if earlier else None
            _write(root, name, content, mode if content is not None else None)
        except (OSError, Unrestorable):
            left.append(name)
    return sorted(left)


def apply(
    root: Path, targets: dict[str, bytes | tuple[bytes, int] | None], folder: Path
) -> list[str]:
    """Make each file of ``targets`` what it says (None: absent) and return those that changed.

    The present state of all of them is saved in ``folder`` first. A file that changes meanwhile, or any failure, puts the
    ones already written back (``put_back``).
    """
    wanted: dict[str, tuple[bytes, int | None] | None] = {
        name: (value, None) if isinstance(value, bytes) else value
        for name, value in targets.items()
    }
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        before = {name: read(root, name) for name in wanted}
    except (OSError, Unrestorable) as exc:
        raise ApplyFailed("A file could not be read; nothing was changed.") from exc
    listed = []
    for index, (name, present) in enumerate(before.items()):
        blob = None
        if present is not None:
            blob = f"{index}.blob"
            private_write(folder / blob, present[0])
        listed.append(
            {
                "path": name,
                "blob": blob,
                "mode": present[1] if present else None,
                "sha256": hashlib.sha256(present[0]).hexdigest() if present else None,
            }
        )
    private_write(folder / "manifest.json", json.dumps(listed).encode())
    changed = [
        name
        for name, value in wanted.items()
        if (value is None) != (before[name] is None)
        or (
            value is not None and (previous := before[name]) is not None and value[0] != previous[0]
        )
    ]
    done: list[str] = []
    try:
        for name in changed:
            if read(root, name) != before[name]:
                raise OSError(errno.EBUSY, "changed while restoring")
            value, present = wanted[name], before[name]
            done.append(name)
            if value is None:
                _write(root, name, None, None)
            else:
                _write(root, name, value[0], present[1] if present else value[1])
    except (OSError, Unrestorable) as exc:
        written = {name: None if (value := wanted[name]) is None else value[0] for name in done}
        raise ApplyFailed(
            "The files could not be written.", put_back(root, before, written)
        ) from exc
    return changed
