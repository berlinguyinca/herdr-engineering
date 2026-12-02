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
import tempfile
import threading
from pathlib import Path

log = logging.getLogger(__name__)

MAX_PER_DOOR = 500
MAX_AGE_SECONDS = 14 * 86400
PRUNE_EVERY_SECONDS = 3600.0
_MAX_FIELD = 200
_last_prune: dict[str, float] = {}
_lock = threading.Lock()


def _file_name(user: str) -> str:
    return hashlib.sha256(user.encode("utf-8")).hexdigest()[:32] + ".json"


def prune_spool(spool_dir: Path, *, now: float, max_age: float = MAX_AGE_SECONDS) -> int:
    """Delete request files older than ``max_age`` seconds (by mtime); the number removed. Never raises."""
    removed = 0
    try:
        for path in Path(spool_dir).glob("*.json"):
            try:
                if now - path.lstat().st_mtime > max_age:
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


def spool_request(spool_dir: Path, *, user: str, email: str, door: str, share_id: str,
                  invited_by: str | None, now: float, cap: int = MAX_PER_DOOR) -> bool:
    """Write (or replace) this person's request. False when the door's spool is full or unwritable; never raises."""
    spool_dir = Path(spool_dir)
    try:
        _prune_when_due(spool_dir, now)
        target = spool_dir / _file_name(user)
        if not target.exists() and sum(1 for _ in spool_dir.glob("*.json")) >= cap:
            log.warning("access request spool %s is full (%d): this request is not recorded", door, cap)
            return False
        body = {"user": user, "email": email, "door": door, "share_id": share_id,
                "invited_by": invited_by if isinstance(invited_by, str) and len(invited_by) <= _MAX_FIELD else None,
                "at": now}
        fd, tmp = tempfile.mkstemp(dir=spool_dir, prefix=".req-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f, sort_keys=True)
            os.chmod(tmp, 0o644)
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
