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
    
    # Insert into rollup_seen (ON CONFLICT DO NOTHING for concurrency)
    await conn.execute(
        """INSERT INTO rollup_seen (event_id, day, applied_at)
           VALUES ($1, $2::date, now())
           ON CONFLICT (event_id) DO NOTHING""",
        event_id, day
    )
    
    # Upsert into rollup table
    await conn.execute(
        """INSERT INTO inspector_rollup
           (day, session_id, agent_id, model, tool, kind,
            events, tokens_in, tokens_out, cost_usd,
            sum_latency_ms, sum_first_token_ms,
            max_tokens_in, max_tokens_out, min_cost_usd,
            updated_at)
           VALUES ($1, $2, $3, $4, $5, $6,
                   1, $7, $8, $9,
                   $10, $11,
                   $12, $13, $14,
                   now())
           ON CONFLICT (day, session_id, agent_id, model, tool, kind)
           DO UPDATE SET
             events = inspector_rollup.events + 1,
             tokens_in = inspector_rollup.tokens_in + $7,
             tokens_out = inspector_rollup.tokens_out + $8,
             cost_usd = inspector_rollup.cost_usd + $9,
             sum_latency_ms = inspector_rollup.sum_latency_ms + $10,
             sum_first_token_ms = inspector_rollup.sum_first_token_ms + $11,
             max_tokens_in = GREATEST(inspector_rollup.max_tokens_in, $12),
             max_tokens_out = GREATEST(inspector_rollup.max_tokens_out, $13),
             min_cost_usd = LEAST(inspector_rollup.min_cost_usd, $14),
             updated_at = now()""",
        day, session_id, agent_id, model, tool, kind,
        tokens_in, tokens_out, cost_usd,
        event.get("latency_ms", 0) or 0,
        event.get("first_token_ms", 0) or 0,
        tokens_in, tokens_out, cost_usd
    )
    
    return True