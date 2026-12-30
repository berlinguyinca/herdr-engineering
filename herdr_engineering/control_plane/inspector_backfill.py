"""One explicitly enabled scan of inspector detail. Never remove journal or archive rows."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import timedelta

from asyncpg import Connection

from .inspector import DURABLE_KINDS
from .inspector_rollup import apply_event
from .inspector_store_sql import insert_inspector_event

_JOURNAL = "fabric_events"
_ARCHIVE = "fabric_events_archive"
_TYPES = sorted("inspector." + kind for kind in DURABLE_KINDS)


@dataclass(frozen=True)
class BackfillConfig:
    enabled: bool = False
    dry_run: bool = True
    batch_size: int = 250
    max_rows_per_second: int = 500

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.dry_run) is not bool:
            raise ValueError("enabled and dry_run must be booleans")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 10000:
            raise ValueError("batch_size must be an integer between 1 and 10000")
        if type(self.max_rows_per_second) is not int or self.max_rows_per_second < 1:
            raise ValueError("max_rows_per_second must be a positive integer")


@dataclass(frozen=True)
class BatchResult:
    scanned: int
    applied: int
    complete: bool


async def _batch(conn: Connection, cfg: BackfillConfig) -> BatchResult:
    if not cfg.dry_run:
        await conn.execute("""INSERT INTO inspector_backfill_cursor(source,last_event_id,last_actor)
                              VALUES ('fabric_events','','') ON CONFLICT DO NOTHING""")
    cursor = await conn.fetchrow(
        "SELECT * FROM inspector_backfill_cursor WHERE singleton"
        + ("" if cfg.dry_run else " FOR UPDATE")
    )
    if cursor is None or cursor["complete"]:
        source, sequence, last, actor = _JOURNAL, None, "", ""
    else:
        source, sequence, last, actor = (
            cursor["source"],
            cursor["last_sequence"],
            cursor["last_event_id"],
            cursor["last_actor"],
        )
    if source not in (_JOURNAL, _ARCHIVE):
        raise ValueError("invalid backfill source")
    # Never skip a second principal with the same event ID, even on a batch boundary.
    # Lead with the indexed sequence on both the live and archived journal.
    after = (
        "AND (sequence,event_id,coalesce(actor->>'id',''))>($3,$4,$5)"
        if sequence is not None
        else ""
    )
    args = (sequence, last, actor) if sequence is not None else ()
    rows = await conn.fetch(
        f"""
        SELECT event_id,actor,sequence,entity_id,entity_type,event_type,source_timestamp,
               ingest_timestamp,session_id,payload,coalesce(actor->>'id','') AS principal
        FROM {source}
        WHERE entity_type='inspector' AND entity_id IS NOT NULL AND entity_id<>''
          AND event_type=ANY($1::text[]) {after}
        ORDER BY sequence,event_id,coalesce(actor->>'id','') LIMIT $2
    """,
        _TYPES,
        cfg.batch_size,
        *args,
    )
    end = len(rows) < cfg.batch_size
    complete = end and source == _ARCHIVE
    if cfg.dry_run:
        return BatchResult(len(rows), 0, complete)
    cutoff = await conn.fetchval("SELECT statement_timestamp()") - timedelta(days=30)
    applied = 0
    for row in rows:
        event = dict(row)
        for name in ("payload", "actor"):
            if isinstance(event[name], str):
                event[name] = json.loads(event[name])
        payload = event["payload"]
        if not isinstance(payload, dict) or payload.get("kind") != event["event_type"].removeprefix(
            "inspector."
        ):
            raise ValueError(f"invalid inspector payload in {source} event_id={event['event_id']}")
        write = insert_inspector_event if event["ingest_timestamp"] >= cutoff else apply_event
        applied += int(await write(conn, event))
    if end:
        source, sequence, last, actor = _ARCHIVE, None, "", ""
    else:
        sequence, last, actor = rows[-1]["sequence"], rows[-1]["event_id"], rows[-1]["principal"]
    await conn.execute(
        """UPDATE inspector_backfill_cursor SET source=$1,last_event_id=$2,
                        last_actor=$3,complete=$4,last_sequence=$5,updated_at=clock_timestamp() WHERE singleton""",
        source,
        last,
        actor,
        complete,
        sequence,
    )
    return BatchResult(len(rows), applied, complete)


async def run_batch(conn: Connection, cfg: BackfillConfig) -> BatchResult:
    """Commit progress with the batch. A dry run inspects at most one page."""
    if not cfg.enabled:
        return BatchResult(0, 0, False)
    start = time.monotonic()
    async with conn.transaction(readonly=cfg.dry_run):
        result = await _batch(conn, cfg)
    if not cfg.dry_run:
        await asyncio.sleep(
            max(0, result.scanned / cfg.max_rows_per_second - (time.monotonic() - start))
        )
    return result


async def run(conn: Connection, cfg: BackfillConfig) -> BatchResult:
    """Resume until both sources drain. Start at the beginning on the next invocation."""
    scanned = applied = 0
    while True:
        batch = await run_batch(conn, cfg)
        scanned += batch.scanned
        applied += batch.applied
        if not cfg.enabled or cfg.dry_run or batch.complete:
            return BatchResult(scanned, applied, batch.complete)
