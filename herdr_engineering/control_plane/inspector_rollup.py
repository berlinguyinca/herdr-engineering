"""Idempotent usage rollup writer (issue #1046).

Applies usage events to the rollup table with dedup on event_id so redelivery never double counts.
"""
from __future__ import annotations

from typing import Any


async def apply_event(conn, event: dict[str, Any]) -> bool:
    """Apply a usage event to the rollup, deduped on event_id.
    
    Returns True if the event was applied (not a duplicate), False if already seen.
    
    Increments counters for (day, session, agent, model, tool, kind) in the same transaction.
    """
    event_id = event.get("event_id")
    if not event_id:
        raise ValueError("event_id is required")
    
    # Check dedup table first
    existing = await conn.fetchval(
        "SELECT 1 FROM rollup_seen WHERE event_id = $1",
        event_id
    )
    if existing:
        return False  # already applied
    
    # Extract dimensions
    occurred_at = event.get("occurred_at") or event.get("source_timestamp")
    if not occurred_at:
        raise ValueError("event must have occurred_at or source_timestamp")
    
    from datetime import datetime
    if isinstance(occurred_at, str):
        occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    
    day = occurred_at.date().isoformat()
    session_id = event.get("session_id", "")
    agent_id = event.get("agent_id", "")
    model = event.get("model", "")
    tool = event.get("tool", "")
    kind = event.get("kind", "")
    
    tokens_in = event.get("tokens_in", 0) or 0
    tokens_out = event.get("tokens_out", 0) or 0
    cost_usd = event.get("cost_usd", 0.0) or 0.0
    
    # Insert into rollup_seen first (dedup gate), in transaction
    result = await conn.execute(
        """INSERT INTO rollup_seen (event_id, applied_at)
           VALUES ($1, now())
           ON CONFLICT (event_id) DO NOTHING""",
        event_id
    )
    
    # Check if we actually inserted (not a duplicate)
    if result == "INSERT 0 0":
        return False  # already seen
    
    # Upsert into rollup table (schema matches migration 0057)
    await conn.execute(
        """INSERT INTO inspector_rollup
           (day, session_id, agent_id, model_id, tool_name, event_kind,
            count, first_seen, last_seen)
           VALUES ($1, $2, $3, $4, $5, $6,
                   1, now(), now())
           ON CONFLICT (day, session_id, agent_id, model_id, tool_name, event_kind)
           DO UPDATE SET
             count = inspector_rollup.count + 1,
             last_seen = now()""",
        day, session_id, agent_id, model, tool, kind
    )
    
    return True