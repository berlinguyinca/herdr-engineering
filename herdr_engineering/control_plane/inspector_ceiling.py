"""Inspector store memory ceiling (issue #1061).

The control-plane memory design (`docs/specs/2026-12-05-control-plane-memory-design.md`, W2 table) lowers the
inspector store's default total-bytes ceiling from 256 MB to 128 MiB. ``inspector.DEFAULT_LIMITS`` is where the
store actually reads its default, so that is the constant that moves; this module owns the value and the
preference-override rule so the number lives in one place.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The effective limit participates in the snapshot fingerprint. Pin 128000000
#: explicitly to reuse a snapshot written with the previous default.
INSPECTOR_STORE_DEFAULT_CEILING = 134_217_728

#: Preferences may tighten or loosen the total, but never past this. Imported lazily because ``inspector`` imports
#: the default from here, so a top-level import would be circular.
_CEILING_KEY = "max_total_bytes"


def hard_ceiling() -> int:
    """The hard ceiling ``inspector`` allows for total bytes."""
    from .inspector import HARD_CEILINGS

    return HARD_CEILINGS[_CEILING_KEY]


def get_inspector_store_ceiling(prefs: Mapping[str, Any] | None = None) -> int:
    """Effective total-bytes ceiling: the preference when one is given, else the 128 MiB default.

    A preference is clamped to the hard ceiling, so a bogus or over-large value cannot raise the store's budget
    past what the process can hold. A non-integer or non-positive value is ignored rather than trusted: the
    default is safer than a ceiling of 0 bytes, which would evict every event immediately.
    """
    if prefs:
        raw = prefs.get(_CEILING_KEY)
        if type(raw) is int and raw > 0:
            return min(raw, hard_ceiling())
    return INSPECTOR_STORE_DEFAULT_CEILING
