"""Persist already-sanitized inspector detail and rollups in one transaction."""

from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum

from .inspector import DURABLE_KINDS
from .inspector_rollup import apply_event


class InspectorWriteMode(StrEnum):
    JOURNAL = "journal"
    DUAL = "dual"
    TABLES = "tables"


async def insert_inspector_event(conn, ev: dict) -> bool:
    """Return False on redelivery. A surrounding transaction may also own a journal append.

    The detail primary key includes the partition timestamp, so rollup_seen
    supplies the cross-partition identity check even on a delayed retry.
    """
    payload = ev["payload"]
    kind = payload["kind"]
    if (
        ev["entity_type"] != "inspector"
        or kind not in DURABLE_KINDS
        or ev["event_type"] != "inspector." + kind
    ):
        raise ValueError("expected a durable inspector event")
    stamp = ev["ingest_timestamp"]
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp)
    source = ev["source_timestamp"]
    if isinstance(source, str):
        source = datetime.fromisoformat(source)
    async with conn.transaction():
        if not await apply_event(conn, ev):
            return False
        await conn.execute(
            """
            INSERT INTO inspector_events(actor_id,event_id,ingest_time,session_id,agent_id,
                                         model_id,tool_name,event_kind,payload,sequence,source_timestamp)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11)
        """,
            (ev.get("actor") or {}).get("id") or "",
            ev["event_id"],
            stamp,
            ev.get("session_id") or ev["entity_id"],
            payload.get("agent_id"),
            payload.get("model"),
            payload.get("tool"),
            kind,
            json.dumps(payload),
            ev["sequence"],
            source,
        )
    return True
