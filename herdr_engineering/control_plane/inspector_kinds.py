"""Which inspector kinds stay in the journal versus move to ``inspector_events`` (issue #1045).

The journal (``fabric_events``, entity_type ``inspector``) is replayed to rebuild the in-memory
``InspectorStore``. A kind must therefore stay in the journal for as long as replay needs it; once the detail
lives in its own day-partitioned table, the kinds that only need to be *readable* can leave the journal.

The split is **derived**, not invented. ``inspector.REQUIRED_DURABLE_KINDS`` is the set the write path already
treats as load-bearing: ``repo._persist_inspector`` sends exactly those through ``sink.record_required`` (an
acknowledged write, because losing them breaks capture) and every other durable kind through the best-effort
``sink.record``. Replay reconstructs a session from the required kinds; the rest is detail. So the retained set
is ``REQUIRED_DURABLE_KINDS``, and this module only names it and answers the write path's question.

``is_moved`` is the single definition; nothing else may decide.
"""
from __future__ import annotations

from typing import Final

from .inspector import DURABLE_KINDS, REQUIRED_DURABLE_KINDS

#: Kinds that must stay in the journal: the ones ``repo._persist_inspector`` writes through the acknowledged
#: path and replay reads back to rebuild session state. Derived from ``inspector`` so it cannot drift from the
#: write path -- adding a kind there adds it here.
RETAINED_KINDS: Final[frozenset[str]] = frozenset(REQUIRED_DURABLE_KINDS)

#: Kinds that are durable detail and may move to ``inspector_events``. Anything not durable at all is neither:
#: it was never written to the journal, so there is nothing to move.
MOVABLE_KINDS: Final[frozenset[str]] = frozenset(DURABLE_KINDS - REQUIRED_DURABLE_KINDS)


#: Kinds the store renders but never persists. ``reasoning`` is deliberately memory-only (the ``inspector``
#: module docstring: "reasoning remains memory-only" and it is never synthesised), so it is in neither durable
#: set and must never be marked movable -- moving it would start persisting it.
MEMORY_ONLY_KINDS: Final[frozenset[str]] = frozenset({"reasoning"})


def retained_kinds() -> frozenset[str]:
    """The inspector kinds that must stay in the journal for replay to rebuild session state."""
    return RETAINED_KINDS


def is_moved(kind: str) -> bool:
    """True when ``kind`` is durable detail that may live in ``inspector_events`` instead of the journal.

    False for retained kinds and for any kind that is not durable at all: an unknown kind has no journal row to
    move, so it is never "moved".
    """
    return kind in MOVABLE_KINDS
