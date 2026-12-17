"""Which inspector kinds stay in the journal versus move to ``inspector_events`` (issue #1045).

``inspector_kinds`` derives its split from ``inspector.DURABLE_KINDS`` / ``REQUIRED_DURABLE_KINDS`` rather than
listing kind names of its own, so the tests assert the derivation holds and that the two sets it is built from
stay disjoint. A hand-written list here would pass while drifting from the store it describes.
"""
from __future__ import annotations

import pytest

from herdr_engineering.control_plane.inspector import (
    _VIEW_KINDS,
    DURABLE_KINDS,
    REQUIRED_DURABLE_KINDS,
)
from herdr_engineering.control_plane.inspector_kinds import (
    MEMORY_ONLY_KINDS,
    MOVABLE_KINDS,
    is_moved,
    retained_kinds,
)


def test_retained_kinds_are_exactly_the_replay_essential_ones():
    """The journal must keep every kind a replay needs; that set is REQUIRED_DURABLE_KINDS and nothing else."""
    assert retained_kinds() == REQUIRED_DURABLE_KINDS
    assert retained_kinds() == frozenset({"message", "tool", "file", "usage"})


def test_retained_kinds_is_a_frozenset():
    kinds = retained_kinds()
    assert isinstance(kinds, frozenset)
    assert kinds, "an empty retained set would move every kind out of the journal"


def test_movable_kinds_are_the_complement_within_durable_kinds():
    """Movable is what the store persists as detail: DURABLE_KINDS minus what replay requires."""
    assert MOVABLE_KINDS == frozenset({"capabilities", "association", "model", "lifecycle", "test"})
    assert set(retained_kinds()) | set(MOVABLE_KINDS) == set(DURABLE_KINDS)
    assert not set(retained_kinds()) & set(MOVABLE_KINDS)


def test_is_moved_false_for_every_retained_kind():
    for kind in retained_kinds():
        assert not is_moved(kind), f"{kind} is required for replay and must not move"


def test_is_moved_true_for_every_movable_kind():
    for kind in MOVABLE_KINDS:
        assert is_moved(kind), f"{kind} is persisted as detail and should move"


@pytest.mark.parametrize("kind", ["telemetry", "custom_event", "unknown_kind", "", "usage "])
def test_an_unknown_kind_does_not_move(kind):
    """A kind the store does not know is not durable at all: moving it would lose it, not shrink the journal.

    The write path (a later issue) must therefore treat is_moved() as 'known and movable', not as 'not retained'.
    """
    assert not is_moved(kind)


def test_a_view_kind_is_either_durable_or_deliberately_memory_only():
    """Every kind a view renders must be accounted for, or a journal rebuild silently blanks that view.

    ``reasoning`` is the deliberate exception: the module docstring says it stays memory-only and is never
    synthesised, so it is in neither durable set on purpose. Asserting the split explicitly means adding a new
    view kind without deciding where it lives fails here instead of in production.
    """
    view_kinds = {k for kinds in _VIEW_KINDS.values() for k in kinds}
    durable = set(DURABLE_KINDS)
    unaccounted = view_kinds - durable - MEMORY_ONLY_KINDS
    assert not unaccounted, f"these view kinds are in neither set and the split never decided them: {sorted(unaccounted)}"
    assert set(retained_kinds()) | set(MOVABLE_KINDS) | set(MEMORY_ONLY_KINDS) >= view_kinds


def test_reasoning_is_memory_only_and_never_moves():
    """Reasoning is never persisted, so it is retained (never moved) and absent from both durable sets."""
    assert "reasoning" in MEMORY_ONLY_KINDS
    assert "reasoning" not in DURABLE_KINDS
    assert not is_moved("reasoning")


def test_is_moved_is_defined_only_here():
    """The acceptance criterion: one definition, so the write path cannot grow a second, divergent rule."""
    from herdr_engineering.control_plane import inspector

    assert not hasattr(inspector, "is_moved"), "inspector.py must not define its own is_moved"
    assert not hasattr(inspector, "MOVABLE_KINDS")
