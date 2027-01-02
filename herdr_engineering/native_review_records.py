"""Read-only provider records. Authority to read a checkout never implies authority to mutate it."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any


def _text(value: object, maximum: int, *, identifier: bool = False) -> str:
    if not isinstance(value, str) or len(value.encode()) > maximum or "\x00" in value:
        raise ValueError
    if identifier and (not value.strip() or not value.isprintable() or value.strip() != value):
        raise ValueError
    return value


def _projection(item: dict) -> dict[str, Any]:
    result: dict[str, Any] = {
        k: _text(item[k], 180, identifier=True) for k in ("project_id", "session_id")
    }
    if item.get("milestone_id") is not None:
        result["milestone_id"] = _text(item["milestone_id"], 180, identifier=True)
    if "checkpoints" in item:
        history = item["checkpoints"]
        if not isinstance(history, list) or len(history) > 500:
            raise ValueError
        points = []
        seen = set()
        for point in history:
            key = _text(point["id"], 180, identifier=True)
            if key in seen:
                raise ValueError
            seen.add(key)
            points.append(
                {
                    "id": key,
                    "message": _text(point["message"], 8000),
                    "diff": _text(point["diff"], 500000),
                }
            )
        result["checkpoints"] = points
    if "pull_request" in item:
        pr = item["pull_request"]
        comments = pr["comments"]
        if not isinstance(comments, list) or len(comments) > 200:
            raise ValueError
        result["pull_request"] = {
            "status": _text(pr["status"], 256, identifier=True),
            "changes": _text(pr["changes"], 500000),
            "comments": [_text(c, 10000) for c in comments],
        }
    return result


def enrich(snapshot: dict, path: Path | None, owner: str, root: Path) -> dict:
    result = dict(snapshot)
    changed = snapshot.get("changes", "")
    count = sum(line.startswith("diff --git ") for line in changed.splitlines())
    if count:
        title = f"Update {count} tracked file" + ("s" if count != 1 else "")
        result.update(
            commit_message=title,
            title=title,
            description=f"Review the {count} tracked file changes in this snapshot.\n\nTesting and expected behavior remain to be documented.",
        )
    if path is None or not owner:
        return result
    try:
        if path.resolve() != path or path.is_relative_to(root):
            return result
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                return result
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            return result
        document = json.loads(raw)
        if not isinstance(document, dict) or document.get("owner") != owner:
            return result
        entries = document["sessions"]
        if not isinstance(entries, list) or len(entries) > 256:
            return result
        matches = [
            item
            for item in entries
            if isinstance(item, dict)
            and item.get("checkout") == str(root)
            and all(
                item.get(key) == snapshot.get(key) for key in ("branch", "session_key", "revision")
            )
        ]
        if len(matches) == 1:
            result.update(_projection(matches[0]))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        pass
    return result
