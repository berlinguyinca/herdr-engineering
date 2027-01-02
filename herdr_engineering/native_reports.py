"""Read-only, explicitly configured projections for native clients."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import select
import stat
import subprocess
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any


def _label(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 128
        or not value.isprintable()
    ):
        raise ValueError
    return value.strip()


def _schedule(row: dict, project: str) -> dict:
    spec = row["trigger_spec"]
    if not isinstance(spec, dict):
        raise ValueError
    if row["trigger_type"] == "interval":
        amount = spec.get("amount", 1)
        unit = spec.get("every", "minutes")
        if type(amount) is not int or amount <= 0 or unit not in ("minutes", "hours", "days"):
            raise ValueError
        schedule = f"Every {amount} {unit}"
    elif row["trigger_type"] == "daily":
        days = spec.get("days") or []
        clock = spec.get("time", "09:00")
        if not isinstance(days, list) or any(
            day not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun") for day in days
        ):
            raise ValueError
        datetime.strptime(clock, "%H:%M")
        schedule = (", ".join(days) or "Daily") + " " + clock
    else:
        raise ValueError
    if type(row["enabled"]) is not bool:
        raise ValueError
    upcoming = row.get("next_at")
    return {
        "id": _label(row["routine_id"]),
        "project": _label(project),
        "name": _label(row["name"]),
        "schedule": schedule,
        "timezone": _label(row["timezone"]),
        "enabled": row["enabled"],
        "next_at": datetime.fromisoformat(upcoming).isoformat() if upcoming else None,
    }


def _account(row: dict) -> dict:
    if not isinstance(row, dict) or not isinstance(row.get("days"), list):
        raise ValueError
    # Only explicitly assigned aliases. No credentials, prompts, session IDs or raw inspector events.
    result: dict[str, Any] = {}
    for key in ("account", "provider"):
        name = _label(row[key])
        if not re.fullmatch(r"[\w .-]{1,48}", name):
            raise ValueError
        result[key] = name
    for key in ("session_remaining_percent", "weekly_remaining_percent"):
        if (value := row.get(key)) is not None:
            if type(value) not in (float, int) or not 0 <= value <= 100:
                raise ValueError
            result[key] = value
    if "generated_at" in row:
        stamp = datetime.fromisoformat(row["generated_at"])
        if stamp.tzinfo is None:
            raise ValueError
        result["generated_at"] = stamp.isoformat()
    if "retention_days" in row:
        days_kept = row["retention_days"]
        if type(days_kept) is not int or not 1 <= days_kept <= 30:
            raise ValueError
        result["retention_days"] = days_kept
    days = {}
    for item in row["days"]:
        day = date.fromisoformat(item["date"]).isoformat()
        if day in days or any(
            type(item[k]) is not int or not 0 <= item[k] < 2**63 for k in ("input", "output")
        ):
            raise ValueError
        price = item.get("estimated_usd")
        if price is not None and (
            type(price) not in (int, float) or not math.isfinite(price) or price < 0
        ):
            raise ValueError
        days[day] = {
            "date": day,
            "input": item["input"],
            "output": item["output"],
            "estimated_usd": price,
        }
    result["days"] = list(days.values())
    return result


def read_report(path: Path | None, user: str) -> dict:
    """Read a bounded owner-only export. Invalid sections fail closed independently."""
    if path is None:
        return {}
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                return {}
            raw = stream.read(1_000_001)
            if len(raw) > 1_000_000:
                return {}
            data = json.loads(raw)
        if not isinstance(data, dict) or data.get("owner") != user or not user:
            return {}
    except (OSError, ValueError, RecursionError):
        return {}
    result = {}
    try:
        projects = data["projects"]
        routines = data["routines"]
        if isinstance(projects, dict) and isinstance(routines, list) and len(routines) <= 500:
            rows = [
                _schedule(r, projects[r["routine_id"]])
                for r in routines
                if r["routine_id"] in projects
            ]
            if len({r["id"] for r in rows}) == len(rows):
                result["schedules"] = rows
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    try:
        accounts = data["accounts"]
        if isinstance(accounts, list) and len(accounts) <= 128:
            result["accounts"] = [_account(a) for a in accounts]
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    return result


def _wait_for_exit(process: subprocess.Popen[bytes], deadline: float) -> int:
    try:
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git did not exit before the review deadline") from exc


def review_changes(cwd: Path, roots: tuple[Path, ...], session: str) -> dict:
    """Only inspect an explicitly trusted checkout. No client-supplied paths or Git arguments."""
    if not session or not cwd.is_absolute():
        raise ValueError
    path = cwd.resolve(strict=True)
    root = max(
        (r for r in roots if path.is_relative_to(r) and r == r.resolve(strict=True)),
        key=lambda r: len(r.parts),
        default=None,
    )
    if root is None:
        raise ValueError

    def git(*args: str) -> bytes:
        env = {
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
        }
        with subprocess.Popen(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=path,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                assert process.stdout is not None
                deadline = time.monotonic() + 5
                data = bytearray()
                while len(data) <= 1_000_000:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                        raise ValueError
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        if _wait_for_exit(process, deadline):
                            raise ValueError
                        return bytes(data)
                    data.extend(chunk)
                raise ValueError
            finally:
                if process.poll() is None:
                    process.kill()

    if Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))) != root:
        raise ValueError
    # Even --no-textconv and --no-ext-diff allow clean and process filters.
    # Suppressing a required filter could show different content than Git would commit.
    names = git("config", "--includes", "--null", "--name-only", "--list")
    if any(
        name.startswith(b"filter.") and name.endswith((b".clean", b".process"))
        for name in names.lower().split(b"\0")
    ):
        raise ValueError(
            "Review is unavailable for checkouts with local Git clean or process filters"
        )
    branch = git("branch", "--show-current").decode().strip()
    head = git("rev-parse", "HEAD")
    patch = git(
        "diff",
        "--no-color",
        "--no-textconv",
        "--no-ext-diff",
        "--ignore-submodules=all",
        "HEAD",
        "--",
    )
    return {
        "branch": branch or None,
        "changes": patch.decode(errors="replace"),
        "session_key": session,
        "revision": hashlib.sha256(head + patch).hexdigest(),
    }
