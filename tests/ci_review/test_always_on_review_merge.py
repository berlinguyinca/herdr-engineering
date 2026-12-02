"""Merge cadence of the herdr-always-on-review timer: it must run often enough that merges follow green gates."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest

TIMER = (
    Path(__file__).resolve().parents[2] / "deploy" / "ci-review" / "herdr-always-on-review.timer"
)

_UNITS = {
    "us": 1e-6,
    "usec": 1e-6,
    "ms": 1e-3,
    "msec": 1e-3,
    "": 1,
    "s": 1,
    "sec": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "week": 604800,
    "weeks": 604800,
}


def systemd_seconds(span: str) -> float:
    """Convert a systemd time span such as `5min`, `1h`, `300`, `1h 30min` to seconds."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]*)", span.strip().lower())
    assert parts and "".join(f"{n}{u}" for n, u in parts) == re.sub(
        r"\s+", "", span.strip().lower()
    ), span
    for _, unit in parts:
        assert unit in _UNITS, f"unsupported systemd time unit {unit!r} in {span!r}"
    return sum(float(n) * _UNITS[u] for n, u in parts)


def test_systemd_seconds_forms() -> None:
    assert systemd_seconds("5min") == 300
    assert systemd_seconds("1h") == 3600
    assert systemd_seconds("300") == 300
    assert systemd_seconds("300s") == 300


def test_systemd_seconds_unknown_unit_is_named() -> None:
    with pytest.raises(AssertionError, match="unsupported systemd time unit 'month' in '2month'"):
        systemd_seconds("2month")


def test_timer_interval_is_short_enough_for_merging() -> None:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # systemd keys are case-sensitive
    parser.read_string(TIMER.read_text())
    interval = systemd_seconds(parser["Timer"]["OnUnitActiveSec"])
    assert 0 < interval <= 600
