"""The lab doors' request spool: one small file per person in a directory only that door writes.

Stdlib only, and kept byte-identical in both packages (the artifact host image copies only its own package). The operator's
collab-public reads these files and registers the person as pending, "invited by <link creator> via <artifact>". A request is
evidence, never approval. File name and JSON shape are read by the operator side; change both together.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
from pathlib import Path

log = logging.getLogger(__name__)

MAX_PER_DOOR = 500
MAX_AGE_SECONDS = 14 * 86400
PRUNE_EVERY_SECONDS = 3600.0
_MAX_FIELD = 200
_MAX_EMAIL = 254
_MAX_USER = 128
_MAX_BODY = 4096
TMP_MAX_AGE_SECONDS = 3600.0
_last_prune: dict[str, float] = {}
_lock = threading.Lock()


def _file_name(user: str) -> str:
    return hashlib.sha256(user.encode("utf-8")).hexdigest()[:32] + ".json"


def prune_spool(spool_dir: Path, *, now: float, max_age: float = MAX_AGE_SECONDS) -> int:
    """Delete request files older than ``max_age`` seconds (by mtime), and ``.req-*.tmp`` leftovers of a crashed write
    older than an hour; the number removed. Never raises."""
    removed = 0
    try:
        found = [(p, max_age) for p in Path(spool_dir).glob("*.json")]
        found += [(p, TMP_MAX_AGE_SECONDS) for p in Path(spool_dir).glob(".req-*.tmp")]
        for path, limit in found:
            try:
                if now - path.lstat().st_mtime > limit:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def _prune_when_due(spool_dir: Path, now: float) -> None:
    key = str(spool_dir)
    with _lock:
        last = _last_prune.get(key)
        if last is not None and last <= now < last + PRUNE_EVERY_SECONDS:
            return
        _last_prune[key] = now
    prune_spool(spool_dir, now=now)


def _file_mode(spool_dir: Path) -> int:
    """A request holds a verified email, so it is private: 0640 (the reader is the same uid).  A setgid spool is the
    group-shared one (the reader is another uid, neither owner nor necessarily in the group): its 2770 directory keeps
    everyone else out, and the file must stay readable to that reader."""
    try:
        return 0o644 if os.stat(spool_dir).st_mode & stat.S_ISGID else 0o640
    except OSError:
        return 0o640


def spool_request(spool_dir: Path, *, user: str, email: str, door: str, share_id: str,
                  invited_by: str | None, now: float, cap: int = MAX_PER_DOOR) -> bool:
    """Write (or replace) this person's request. False when the door's spool is full or unwritable, the user is not
    1-128 characters, or the encoded request exceeds 4096 bytes; never raises. Fields are clamped like the operator's
    ingest does (share_id and invited_by 200 characters, email 254)."""
    spool_dir = Path(spool_dir)
    if not isinstance(user, str) or not 1 <= len(user) <= _MAX_USER:
        log.warning("access request spool %s: user is not 1-%d characters; not recorded", door, _MAX_USER)
        return False
    try:
        _prune_when_due(spool_dir, now)
        target = spool_dir / _file_name(user)
        if not target.exists() and sum(1 for _ in spool_dir.glob("*.json")) >= cap:
            log.warning("access request spool %s is full (%d): this request is not recorded", door, cap)
            return False
        body = {"user": user, "email": str(email)[:_MAX_EMAIL], "door": door, "share_id": str(share_id)[:_MAX_FIELD],
                "invited_by": invited_by[:_MAX_FIELD] if isinstance(invited_by, str) else None, "at": now}
        if len(json.dumps(body, sort_keys=True).encode("utf-8")) > _MAX_BODY:
            log.warning("access request spool %s: request exceeds %d bytes; not recorded", door, _MAX_BODY)
            return False
        fd, tmp = tempfile.mkstemp(dir=spool_dir, prefix=".req-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f, sort_keys=True)
            os.chmod(tmp, _file_mode(spool_dir))
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError as exc:
        log.warning("access request spool %s: not written (%s)", door, type(exc).__name__)
        return False
