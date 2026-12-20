"""Inspector store memory ceiling (issue #1061).

The control-plane memory design (W2) lowers the inspector store's default total-bytes ceiling from 256 MB to
128 MB. These tests hold both halves: the constant, and the fact that ``DEFAULT_LIMITS`` in ``inspector.py``
actually reads it -- a helper nothing calls would pass every assertion here while changing nothing.
"""
from __future__ import annotations

import pytest

from herdr_engineering.control_plane.inspector import DEFAULT_LIMITS, HARD_CEILINGS
from herdr_engineering.control_plane.inspector_ceiling import (
    INSPECTOR_STORE_DEFAULT_CEILING,
    get_inspector_store_ceiling,
)


def test_default_ceiling_is_128mb():
    assert INSPECTOR_STORE_DEFAULT_CEILING == 128_000_000


def test_inspector_default_limits_use_the_lowered_ceiling():
    """The number must reach the store: DEFAULT_LIMITS is what InspectorStore reads, not the helper."""
    assert DEFAULT_LIMITS["max_total_bytes"] == 128_000_000
    assert DEFAULT_LIMITS["max_total_bytes"] != 256_000_000, "the old 256 MB default is still in effect"


def test_default_is_below_the_hard_ceiling():
    """A default above its own hard ceiling would make the clamp meaningless."""
    assert INSPECTOR_STORE_DEFAULT_CEILING < HARD_CEILINGS["max_total_bytes"]


def test_no_preferences_returns_the_default():
    assert get_inspector_store_ceiling(None) == 128_000_000
    assert get_inspector_store_ceiling({}) == 128_000_000


def test_an_explicit_override_is_honoured():
    """The design says this is a config-only change: an operator setting a value still wins."""
    assert get_inspector_store_ceiling({"max_total_bytes": 64_000_000}) == 64_000_000
    assert get_inspector_store_ceiling({"max_total_bytes": 200_000_000}) == 200_000_000


def test_an_override_past_the_hard_ceiling_is_clamped():
    """Preferences tighten or loosen, never past HARD_CEILINGS."""
    assert get_inspector_store_ceiling({"max_total_bytes": 2_000_000_000}) == HARD_CEILINGS["max_total_bytes"]
    assert get_inspector_store_ceiling({"max_total_bytes": 1_000_000_000}) == HARD_CEILINGS["max_total_bytes"]


@pytest.mark.parametrize("value", [True, 1.5, "42", 0, -1, "not-a-number", None, float("inf"), float("nan")])
def test_a_nonsensical_override_falls_back_to_the_default(value):
    """A zero or non-numeric override must not silently disable the store's only memory bound."""
    assert get_inspector_store_ceiling({"max_total_bytes": value}) == 128_000_000


def test_other_preference_keys_do_not_move_the_ceiling():
    """Only max_total_bytes is the ceiling; an unrelated key must not be mistaken for it."""
    assert get_inspector_store_ceiling({"max_events_per_session": 10}) == 128_000_000
