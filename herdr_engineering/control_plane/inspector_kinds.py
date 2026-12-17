"""W1: Moved versus retained inspector kinds (issue #1045).

Single source for what kinds stay in the journal vs move to inspector_events table.
"""
from __future__ import annotations

from typing import Final


# Kinds that are consumed by projection reducers and must stay in the journal
# for replay. All other kinds can be moved to inspector_events.
# These match the kinds used in projection_replay.py reducers.
_RETAINED_KINDS: Final[frozenset[str]] = frozenset([
    "message",           # conversation messages
    "tool_call",         # tool invocations
    "tool_result",       # tool results
    "error",             # error events
    "session_start",     # session lifecycle
    "session_end",       # session lifecycle
    "checkpoint",        # checkpoint markers
    "projection_update", # projection state changes
])


def retained_kinds() -> frozenset[str]:
    """Return the set of inspector kinds that must stay in the journal.
    
    These kinds are consumed by projection reducers and cannot be moved
    to inspector_events without breaking replay.
    """
    return _RETAINED_KINDS


def is_moved(kind: str) -> bool:
    """Return True if this kind should be moved to inspector_events.
    
    Moved kinds are not consumed by projection reducers and can be
    written to the inspector_events table instead of the journal.
    """
    return kind not in _RETAINED_KINDS