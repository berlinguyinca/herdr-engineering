"""Rehearse a verified table cutover on an isolated restore. No scheduler or live entry point."""

from __future__ import annotations

from dataclasses import dataclass

from asyncpg import Connection

from .inspector_backfill import _TYPES
from .inspector_snapshot import decode, matches_basis, table_count

_REPRESENTED = (
    "event_id", "sequence", "event_type", "entity_type", "entity_id", "session_id",
    "payload", "source_timestamp", "ingest_timestamp", "schema_version", "actor",
    "archived_at", "projection_position", "recovery_instance",
)
_SOURCES = ("fabric_events", "fabric_events_archive")


@dataclass(frozen=True)
class DeleteConfig:
    enabled: bool = False
    dry_run: bool = True
    batch_size: int = 250

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.dry_run) is not bool:
            raise ValueError("enabled and dry_run must be boolean")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 10000:
            raise ValueError("batch_size must be an integer between 1 and 10000")


async def size_by_entity_type(conn: Connection) -> dict:
    """Whole-row pg_column_size estimates include flattened values and exclude indexes."""
    report = {}
    for source in _SOURCES:
        rows = await conn.fetch(f"""SELECT entity_type, count(*) AS rows, sum(pg_column_size(t)) AS bytes
            FROM {source} t GROUP BY entity_type""")
        report[source] = {
            r["entity_type"]: {"rows": r["rows"], "bytes": int(r["bytes"])} for r in rows
        }
    return report


async def _evidence(conn):
    # Verification takes a shared cursor lock before inserting evidence.
    # Use the same order, then read the latest record under READ COMMITTED.
    await conn.execute("SELECT singleton FROM inspector_backfill_cursor WHERE singleton FOR UPDATE")
    await conn.execute("LOCK TABLE verification_record IN SHARE MODE")
    record = await conn.fetchrow("""
        SELECT v.ts,b.updated_at FROM inspector_backfill_cursor b
        CROSS JOIN (SELECT * FROM verification_record ORDER BY id DESC LIMIT 1) v
        WHERE b.singleton AND b.complete AND v.ok AND v.sample_size>0
            AND v.backfill_at=b.updated_at AND v.ts>b.updated_at FOR UPDATE OF b
    """)
    if not record:
        raise ValueError("current successful verification required after backfill")
    row = await conn.fetchrow(
        "SELECT * FROM inspector_snapshots WHERE id=1 AND created_at > $1 FOR SHARE", record["ts"]
    )
    if not row or not matches_basis(row, True):
        raise ValueError("new table snapshot required after verification")
    state = decode(row["body"])
    if (
        state.get("watermark") != row["watermark"]
        or state.get("count") != row["event_count"]
        or await table_count(conn, row["watermark"]) != row["event_count"]
    ):
        raise ValueError("snapshot no longer covers the detail rows")
    return record["updated_at"], row["watermark"]


async def run_batch(conn: Connection, cfg: DeleteConfig) -> int:
    """Process one source and one bounded batch. A dry run counts only that batch."""
    if not cfg.enabled:
        return 0
    if conn.is_in_transaction():
        raise ValueError("use a dedicated connection outside a transaction")
    async with conn.transaction(isolation="read_committed"):
        await conn.execute("SELECT pg_advisory_xact_lock(770084312)")
        cutoff, watermark = await _evidence(conn)
        for source in _SOURCES:
            # Hold the relation definition through deletion. PostgreSQL quotes
            # identifiers, including future columns. Check SQL NULL directly
            # so that an explicit JSON null still counts as stored metadata.
            await conn.execute(f"LOCK TABLE {source} IN ACCESS SHARE MODE")
            metadata = await conn.fetchval(
                """SELECT coalesce(string_agg(format('j.%I IS NULL', attname), ' AND '), 'TRUE')
                   FROM pg_catalog.pg_attribute
                   WHERE attrelid=$1::text::regclass AND attnum>0 AND NOT attisdropped
                     AND attname::text <> ALL($2::text[])""",
                source, _REPRESENTED,
            )
            # Recheck every replay field. Never remove preferences, envelopes,
            # unsampled differences or rows represented only by an old rollup.
            candidates = f"""
                SELECT j.tableoid AS rel, j.ctid AS tid FROM {source} j
                JOIN inspector_events d ON d.actor_id=coalesce(j.actor->>'id','')
                    AND d.event_id=j.event_id AND d.ingest_time=j.ingest_timestamp
                    AND d.source_timestamp=j.source_timestamp AND d.sequence=j.sequence
                    AND d.session_id=j.entity_id AND d.payload=j.payload
                    AND j.event_type='inspector.'||d.event_kind
                JOIN rollup_seen s ON s.actor_id=d.actor_id AND s.event_id=d.event_id
                WHERE j.entity_type='inspector' AND j.event_type=ANY($1::text[])
                    AND j.schema_version=1 AND ({metadata})
                    AND (j.session_id IS NULL OR j.session_id=d.session_id)
                    AND (j.actor IS NULL OR j.actor=jsonb_build_object('id',d.actor_id))
                    AND j.sequence <= $2 AND j.ingest_timestamp < $3
                ORDER BY j.sequence,j.event_id LIMIT $4
            """
            if cfg.dry_run:
                sql = f"SELECT count(*) FROM ({candidates}) candidates"
            else:
                sql = f"""WITH candidates AS ({candidates} FOR UPDATE OF j FOR SHARE OF d,s),
                    removed AS (DELETE FROM {source} e USING candidates c
                        WHERE e.tableoid=c.rel AND e.ctid=c.tid AND e.entity_type='inspector' RETURNING 1)
                    SELECT count(*) FROM removed"""
            count = await conn.fetchval(sql, _TYPES, watermark, cutoff, cfg.batch_size)
            if count:
                return count
    return 0
