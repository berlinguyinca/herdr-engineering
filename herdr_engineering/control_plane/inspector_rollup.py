"""Idempotent usage rollup writer (issue #1046).

Applies one inspector usage event to ``inspector_rollup``, deduped on actor and event ID so a redelivered event
never double counts. Tables come from migration 0057.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

#: The rollup key. ``day`` is derived from the event's own time, not the ingest time, so a backfill of
#: yesterday's events lands in yesterday's bucket.
KEY_COLUMNS = ("day", "session_id", "agent_id", "model_id", "tool_name", "event_kind")


def _occurred_day(event: dict[str, Any]) -> date:
    """The rollup bucket day, from the event's own timestamp (UTC when naive).

    Returns a ``datetime.date``, not an ISO string: asyncpg binds a ``DATE`` parameter from a date object and
    rejects a str outright, so passing one would fail at the driver rather than in the database.
    """
    occurred_at = event.get("occurred_at") or event.get("source_timestamp")
    if not occurred_at:
        raise ValueError("event must have occurred_at or source_timestamp")
    if isinstance(occurred_at, str):
        occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)
    return occurred_at.astimezone(UTC).date()


async def apply_event(conn, event: dict[str, Any]) -> bool:
    """Apply ``event`` to the rollup. Returns True when it was new, False when already seen.

    Raises ValueError when ``event_id`` or a timestamp is missing.

    The dedup gate and the counter increment are one transaction: ``rollup_seen`` is claimed with
    ``ON CONFLICT DO NOTHING`` and the number of rows that came back decides whether the counter moves. Doing
    the claim and the increment separately would let a crash between them record the event as seen without
    counting it, and would let two concurrent callers both pass a read-then-write check and count it twice.
    ``conn`` must be an ``asyncpg.Connection`` or a transaction that already owns outer work: ``transaction()``
    nests (SAVEPOINT) when one is already open. It is deliberately NOT a pool -- ``asyncpg.Pool`` has no
    ``transaction()`` and would raise AttributeError, so accepting one here would only move the failure to
    runtime while looking supported in the signature.
    """
    event_id = event.get("event_id")
    if not event_id:
        raise ValueError("event_id is required")
    day = _occurred_day(event)
    payload = event.get("payload") or event
    actor_id = (event.get("actor") or {}).get("id") or ""
    kind = payload.get("kind") or (event.get("event_type") or "").removeprefix("inspector.")
    totals = []
    for key in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens"):
        value = payload.get(key)
        totals.append(value if kind == "usage" and type(value) is int and value >= 0 else 0)

    async with conn.transaction():
        claim = await conn.execute(
            "INSERT INTO rollup_seen (actor_id, event_id, applied_at) VALUES ($1, $2, now())"
            " ON CONFLICT (actor_id, event_id) DO NOTHING",
            actor_id, str(event_id),
        )
        if claim != "INSERT 0 1":  # asyncpg reports the row count; anything else means the row was there
            return False

        await conn.execute(
            "INSERT INTO inspector_rollup"
            " (day, session_id, agent_id, model_id, tool_name, event_kind, count,"
            " input_tokens, output_tokens, reasoning_tokens, cache_read_tokens)"
            " VALUES ($1::date, $2, $3, $4, $5, $6, 1, $7, $8, $9, $10)"
            " ON CONFLICT (day, session_id, agent_id, model_id, tool_name, event_kind) DO UPDATE SET"
            " input_tokens = inspector_rollup.input_tokens + EXCLUDED.input_tokens,"
            " output_tokens = inspector_rollup.output_tokens + EXCLUDED.output_tokens,"
            " reasoning_tokens = inspector_rollup.reasoning_tokens + EXCLUDED.reasoning_tokens,"
            " cache_read_tokens = inspector_rollup.cache_read_tokens + EXCLUDED.cache_read_tokens,"
            " count = inspector_rollup.count + 1, last_seen = now()",
            day,
            event.get("session_id") or event.get("entity_id") or "",
            payload.get("agent_id") or "",
            payload.get("model") or "",
            payload.get("tool") or "",
            kind,
            *totals,
        )

    return True
