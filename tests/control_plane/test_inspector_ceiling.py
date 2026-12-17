"""Test W2 inspector store ceiling (issue #1061).

Verifies the default ceiling is 128 MB and can be overridden.
"""
from __future__ import annotations

import pytest

from herdr_engineering.control_plane.inspector_ceiling import (
    INSPECTOR_STORE_DEFAULT_CEILING,
    get_inspector_store_ceiling,
)
from herdr_engineering.control_plane.inspector import HARD_CEILINGS


def test_default_ceiling_is_128mb():
    """Default inspector store ceiling should be 128 MB (134217728 bytes)."""
    assert INSPECTOR_STORE_DEFAULT_CEILING == 134_217_728


def test_get_ceiling_without_prefs():
    """Without preferences, returns default 128 MB."""
    ceiling = get_inspector_store_ceiling(None)
    assert ceiling == 134_217_728


def test_get_ceiling_with_lower_override():
    """Preference can lower the ceiling."""
    prefs = {"max_total_bytes": 64_000_000}
    ceiling = get_inspector_store_ceiling(prefs)
    assert ceiling == 64_000_000


def test_get_ceiling_with_higher_override_clamped():
    """Preference above hard ceiling is clamped."""
    prefs = {"max_total_bytes": 2_000_000_000}
    ceiling = get_inspector_store_ceiling(prefs)
    # Should be clamped to HARD_CEILINGS["max_total_bytes"] = 1_000_000_000
    assert ceiling == HARD_CEILINGS["max_total_bytes"]
    assert ceiling == 1_000_000_000