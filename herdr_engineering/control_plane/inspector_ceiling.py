"""Inspector store memory ceiling (issue #1061).

The control-plane memory design (`docs/specs/2026-12-05-control-plane-memory-design.md`, W2 table) lowers the
inspector store's default total-bytes ceiling from 256 MB to 128 MB. ``inspector.DEFAULT_LIMITS`` is where the
store actually reads its default, so that is the constant that moves; this module owns the value and the
preference-override rule so the number lives in one place.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: 128 MB, down from 256 MB. ``inspector.DEFAULT_LIMITS["max_total_bytes"]`` is seeded from this.
INSPECTOR_STORE_DEFAULT_CEILING = 128_000_000

#: Preferences may tighten or loosen the total, but never past this. Imported lazily because ``inspector`` imports
#: the default from here, so a top-level import would be circular.
_CEILING_KEY = "max_total_bytes"


def hard_ceiling() -> int:
    """The hard ceiling ``inspector`` allows for total bytes."""
    from .inspector import HARD_CEILINGS

    return HARD_CEILINGS[_CEILING_KEY]


def get_inspector_store_ceiling(prefs: Mapping[str, Any] | None = None) -> int:
    """Effective total-bytes ceiling: the preference when one is given, else the 128 MB default.

    A preference is clamped to the hard ceiling, so a bogus or over-large value cannot raise the store's budget
    past what the process can hold. A non-integer or non-positive value is ignored rather than trusted: the
    default is safer than a ceiling of 0 bytes, which would evict every event immediately.
    """
    if prefs:
        raw = prefs.get(_CEILING_KEY)
        if raw is not None:
            try:
                value = int(raw)
            except (TypeError, ValueError, OverflowError):  # inf and nan overflow int() rather than raising TypeError
                return INSPECTOR_STORE_DEFAULT_CEILING
            if value > 0:
                return min(value, hard_ceiling())
    return INSPECTOR_STORE_DEFAULT_CEILING
