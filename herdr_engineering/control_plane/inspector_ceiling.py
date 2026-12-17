"""W2: Lower inspector store default ceiling (issue #1061).

Change default ceiling from 256 MB to 128 MB per spec.
"""
from __future__ import annotations


# Default ceiling lowered from 256 MB to 128 MB per control-plane memory design spec.
# This can still be overridden via preferences up to HARD_CEILINGS["max_total_bytes"].
INSPECTOR_STORE_DEFAULT_CEILING = 134_217_728  # 128 MB


def get_inspector_store_ceiling(prefs: dict[str, int] | None = None) -> int:
    """Return the effective inspector store ceiling.
    
    Returns the default (128 MB) unless overridden by preferences.
    Preferences can increase or decrease up to the hard ceiling.
    """
    if prefs and "max_total_bytes" in prefs:
        # Preference override, clamped to hard ceiling
        from .inspector import HARD_CEILINGS
        return min(prefs["max_total_bytes"], HARD_CEILINGS["max_total_bytes"])
    
    return INSPECTOR_STORE_DEFAULT_CEILING