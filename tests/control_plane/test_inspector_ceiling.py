"""Inspector store memory ceiling (issue #1061).

The control-plane memory design (W2) lowers the inspector store's default total-bytes ceiling from 256 MB to
128 MiB. These tests hold both halves: the constant, and the fact that ``DEFAULT_LIMITS`` in ``inspector.py``
actually reads it -- a helper nothing calls would pass every assertion here while changing nothing.
"""
from __future__ import annotations

import pytest

from herdr_engineering.control_plane.inspector import DEFAULT_LIMITS, HARD_CEILINGS, InspectorStore
from herdr_engineering.control_plane.inspector_ceiling import (
    INSPECTOR_STORE_DEFAULT_CEILING,
    get_inspector_store_ceiling,
)


def test_default_ceiling_is_128mib():
    assert INSPECTOR_STORE_DEFAULT_CEILING == 134_217_728


def test_inspector_default_limits_use_the_lowered_ceiling():
    """The number must reach the store: DEFAULT_LIMITS is what InspectorStore reads, not the helper."""
    assert DEFAULT_LIMITS["max_total_bytes"] == 134_217_728
    assert DEFAULT_LIMITS["max_total_bytes"] != 256_000_000, "the old 256 MB default is still in effect"


def test_default_is_below_the_hard_ceiling():
    """A default above its own hard ceiling would make the clamp meaningless."""
    assert INSPECTOR_STORE_DEFAULT_CEILING < HARD_CEILINGS["max_total_bytes"]


def test_no_preferences_returns_the_default():
    assert get_inspector_store_ceiling(None) == 134_217_728
    assert get_inspector_store_ceiling({}) == 134_217_728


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
    assert get_inspector_store_ceiling({"max_total_bytes": value}) == 134_217_728


def test_other_preference_keys_do_not_move_the_ceiling():
    """Only max_total_bytes is the ceiling; an unrelated key must not be mistaken for it."""
    assert get_inspector_store_ceiling({"max_events_per_session": 10}) == 134_217_728


def test_from_config_default_uses_the_mib_ceiling():
    """The real store path: a config without max_total_bytes gets the 128 MiB default."""
    store = InspectorStore.from_config({})
    assert store.limits["max_total_bytes"] == 134_217_728


def test_from_config_explicit_override_is_honoured():
    """An explicit ``max_total_bytes`` in the fleet file still wins over the default, clamped to HARD_CEILINGS."""
    store = InspectorStore.from_config({"max_total_bytes": 128_000_000})
    assert store.limits["max_total_bytes"] == 128_000_000

    store = InspectorStore.from_config({"max_total_bytes": 2_000_000_000})
    assert store.limits["max_total_bytes"] == HARD_CEILINGS["max_total_bytes"]


def test_legacy_limit_is_a_distinct_policy():
    from herdr_engineering.control_plane.projection_checkpoint import policy_fingerprint
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    default = ControlPlaneRepo()
    pinned = ControlPlaneRepo(inspector_limits={"max_total_bytes": 128_000_000})
    assert policy_fingerprint(default) != policy_fingerprint(pinned)
    assert default.inspector.snapshot_fingerprint() != pinned.inspector.snapshot_fingerprint()
