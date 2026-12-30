"""Read-only, explicitly configured projections for native clients."""

from __future__ import annotations

import json
import math
import os
import re
import stat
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
    """Read a bounded owner-only export. Invalid account data is withheld."""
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
        accounts = data["accounts"]
        if isinstance(accounts, list) and len(accounts) <= 128:
            result["accounts"] = [_account(a) for a in accounts]
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    return result
