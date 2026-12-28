"""Journal retention must preserve replay, independently of acknowledgement policy.

All durable kinds still feed InspectorStore.hydrate. Move none until a second
read path has demonstrated equivalent replay, including associations and tool closure.
"""
from __future__ import annotations

from typing import Final

from .inspector import DURABLE_KINDS

RETAINED_KINDS: Final[frozenset[str]] = frozenset(DURABLE_KINDS)
MOVABLE_KINDS: Final[frozenset[str]] = frozenset(DURABLE_KINDS - RETAINED_KINDS)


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
