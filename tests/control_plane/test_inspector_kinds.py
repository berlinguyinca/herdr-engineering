"""Test W1 inspector kinds (issue #1045).

Verifies retained_kinds() and is_moved() are consistent.
"""
from __future__ import annotations

import pytest

from herdr_engineering.control_plane.inspector_kinds import (
    retained_kinds,
    is_moved,
)


def test_retained_kinds_is_frozenset():
    """retained_kinds() returns a frozenset."""
    kinds = retained_kinds()
    assert isinstance(kinds, frozenset)
    assert len(kinds) > 0


def test_common_kinds_are_retained():
    """Common reducer-consumed kinds are retained."""
    kinds = retained_kinds()
    
    # These should all be retained (consumed by reducers)
    assert "message" in kinds
    assert "tool_call" in kinds
    assert "tool_result" in kinds
    assert "error" in kinds
    assert "session_start" in kinds
    assert "session_end" in kinds


def test_is_moved_false_for_retained():
    """is_moved() returns False for retained kinds."""
    retained = retained_kinds()
    
    for kind in retained:
        assert not is_moved(kind), f"{kind} should not be moved"


def test_is_moved_true_for_unknown():
    """is_moved() returns True for kinds not in retained set."""
    assert is_moved("telemetry")
    assert is_moved("usage")
    assert is_moved("custom_event")
    assert is_moved("unknown_kind")


def test_retained_kinds_consistency():
    """retained_kinds() and is_moved() are consistent."""
    retained = retained_kinds()
    
    # Every retained kind should return is_moved=False
    for kind in retained:
        assert not is_moved(kind)
    
    # Every non-retained kind should return is_moved=True
    test_kinds = ["message", "telemetry", "usage", "custom", "unknown"]
    for kind in test_kinds:
        if kind in retained:
            assert not is_moved(kind)
        else:
            assert is_moved(kind)