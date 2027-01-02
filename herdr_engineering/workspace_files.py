"""Read a bounded, explicit checkout and cached summaries for a verified pane."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

from . import checkpoint_files as files

MAX_TEXT = 256 * 1024
MAX_NAMES = 2000


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env=files.git_env(),
        capture_output=True,
        timeout=5,
        check=True,
    ).stdout


def checkout(cwd: Path, allowed: tuple[Path, ...]) -> Path:
    if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd:
        raise ValueError("unavailable checkout")
    roots = [r for r in allowed if cwd.is_relative_to(r) and r.resolve(strict=True) == r]
    if not roots:
        raise ValueError("unavailable checkout")
    root = max(roots, key=lambda p: len(p.parts))
    if Path(os.fsdecode(_git(cwd, "rev-parse", "--show-toplevel").rstrip(b"\n"))) != root:
        raise ValueError("unexpected checkout")
    return root


def inspect_workspace(root: Path, name: str = "") -> dict[str, Any]:
    """Restrict reads to the current index. Exclude ignored, linked and credential paths."""
    listing = _git(root, "ls-files", "-z", "--cached")
    if len(listing) > 8_000_000:
        raise ValueError("checkout index too large")
    entries = list(
        dict.fromkeys(n for n in listing.decode(errors="surrogateescape").split("\0") if n)
    )
    names = [n for n in entries[:MAX_NAMES] if n.isprintable() and len(n) <= 512]
    refused = files.refused(root, names)
    allowed = [n for n in names if n not in refused]
    try:
        _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        log = ""
    else:
        log = _git(root, "log", "-40", "--no-show-signature", "--format=%H%x00%s").decode(
            errors="replace"
        )
    commits = []
    for row in log.splitlines():
        sha, sep, subject = row.partition("\0")
        if sep and re.fullmatch("[0-9a-f]{40,64}", sha):
            commits.append({"id": sha, "subject": subject[:180]})
    response: dict[str, Any] = {
        "files": allowed,
        "commits": commits,
        "truncated": len(entries) > MAX_NAMES,
    }
    if name:
        if name not in allowed:
            raise ValueError("unavailable file")
        data = _single_file(root, name)
        if data is None or b"\0" in data:
            raise ValueError("unavailable preview")
        response.update(text=data.decode(), path=name, version=files.digest(data))
    return response


def _single_file(root: Path, name: str) -> bytes | None:
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts:
        return None
    with files._folder(root, parts, False) as directory:
        if directory is None:
            return None
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid():
                return None
            data = stream.read(MAX_TEXT + 1)
            return data if len(data) <= MAX_TEXT else None


def session_report(directory: Path, agent: str, session_id: str) -> str | None:
    if agent not in ("codex", "claude", "pi", "opencode") or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", session_id
    ):
        return None
    try:
        if directory.resolve(strict=True) != directory:
            return None
        data = _single_file(directory, f"{agent}-{session_id}.md")
        return data.decode() if data is not None else None
    except (OSError, ValueError, RuntimeError):
        return None
