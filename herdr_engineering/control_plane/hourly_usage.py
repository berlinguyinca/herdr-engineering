"""PostgreSQL token totals. A sweep replaces raw rows and records their request IDs atomically."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import asyncpg

_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
_COUNTERS = ("requests", "failed", *_FIELDS)
_COLUMNS = ", ".join(_COUNTERS)
_SUMS = ", ".join(
    f"sum(trunc(coalesce((payload->>'{key}')::numeric,0))) AS {key}" for key in _FIELDS
)
_UPDATE = ", ".join(f"{k}=llm_usage_hourly.{k}+excluded.{k}" for k in _COUNTERS)
# The same dimensions and request ordering apply on both sides of the retention boundary.
# A missing request ID means a distinct v1 record, even when the payloads are identical.
_SELECT = """
    SELECT DISTINCT ON (coalesce(nullif(payload->>'request_id',''),''),
          CASE WHEN coalesce(payload->>'request_id','')='' THEN ordinal END)
        sha256(convert_to(nullif(payload->>'request_id',''),'UTF8')) AS rid,
        date_trunc('hour',source_timestamp AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS bucket,
        source_timestamp, payload,
        jsonb_build_object('project',payload->>'project', 'model',payload->>'model',
            'mission_id',CASE WHEN source IS NULL OR source='herdr' OR position(':' in mid)>0
                              THEN mid ELSE source||':'||mid END,
            'session_id',coalesce(nullif(payload->>'session_id',''),session_id),
            'source',coalesce(payload->>'source','llm-proxy'),
            'usage_known',coalesce(jsonb_typeof(payload->'input_tokens')='number'
                AND jsonb_typeof(payload->'output_tokens')='number'
                AND (payload->>'schema' IS DISTINCT FROM '2' OR payload->'usage_known'='true'::jsonb),false),
            'error_class',payload->>'error_class') AS dimensions
    FROM (SELECT *, coalesce(payload->>'mission_id',mission_id) AS mid,
                 row_number() OVER () AS ordinal FROM source_rows) r
    ORDER BY coalesce(nullif(payload->>'request_id',''),''),
        CASE WHEN coalesce(payload->>'request_id','')='' THEN ordinal END,
        source_timestamp, ingest_timestamp, event_id
"""
_GROUP = f"""
    SELECT bucket, dimensions, count(*) AS requests,
           count(*) FILTER (WHERE payload->'success' IN ('false'::jsonb,'null'::jsonb)) AS failed,
           {_SUMS}
    FROM eligible GROUP BY bucket, dimensions
"""
_MOVE = f"""
    WITH batch AS (
        SELECT tableoid,ctid FROM fabric_events
        WHERE entity_type='token_usage' AND source_timestamp < $1
        ORDER BY source_timestamp,ingest_timestamp,event_id LIMIT 5000 FOR UPDATE
    ), source_rows AS (
        DELETE FROM fabric_events e USING batch b WHERE e.tableoid=b.tableoid AND e.ctid=b.ctid
        RETURNING e.event_id,e.source_timestamp,e.ingest_timestamp,e.payload,e.session_id,e.mission_id,e.source
    ), ranked AS ({_SELECT}), accepted AS (
        INSERT INTO llm_usage_seen(request_id,bucket)
        SELECT rid,bucket FROM ranked WHERE rid IS NOT NULL
        ON CONFLICT DO NOTHING RETURNING request_id
    ), eligible AS (
        SELECT * FROM ranked WHERE rid IS NULL OR rid IN (SELECT request_id FROM accepted)
    ), saved AS (
        INSERT INTO llm_usage_hourly(bucket,dimension_key,dimensions,{_COLUMNS})
        SELECT bucket,sha256(convert_to(dimensions::text,'UTF8')),dimensions,{_COLUMNS} FROM ({_GROUP}) totals
        ON CONFLICT(bucket,dimension_key) DO UPDATE SET {_UPDATE}
    ) SELECT count(*) FROM source_rows
"""
_READ = f"""
    WITH source_rows AS (
        SELECT event_id,source_timestamp,ingest_timestamp,payload,session_id,mission_id,source FROM fabric_events
        WHERE entity_type='token_usage'
    ), ranked AS ({_SELECT}), eligible AS (
        SELECT * FROM ranked WHERE ($1::timestamptz IS NULL OR source_timestamp >= $1)
        AND NOT EXISTS (SELECT 1 FROM llm_usage_seen WHERE request_id=rid)
    ), combined AS (
        {_GROUP}
        UNION ALL SELECT bucket,dimensions,{_COLUMNS} FROM llm_usage_hourly
        WHERE ($1::timestamptz IS NULL OR bucket >= $1)
    )
    SELECT bucket,dimensions,{_COLUMNS} FROM combined
    WHERE ($2::text IS NULL OR dimensions->>'project'=$2)
      AND ($3::text IS NULL OR dimensions->>'mission_id'=$3)
    ORDER BY bucket
"""


class HourlyUsage:
    """Use independent connections so analytics never occupies the ingest connection."""

    def __init__(self, dsn, run):
        self.dsn = dsn
        self.run = run

    def sweep(self, cutoff: datetime, expires: datetime) -> None:
        self.run(self._sweep(cutoff, expires))

    async def _sweep(self, cutoff, expires):
        conn = await asyncpg.connect(self.dsn, timeout=4, command_timeout=8)
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(770084311)")
                count = await conn.fetchval(_MOVE, cutoff)
                if count < 5000:
                    await conn.execute("DELETE FROM llm_usage_hourly WHERE bucket < $1", expires)
                    await conn.execute("DELETE FROM llm_usage_seen WHERE bucket < $1", expires)
        finally:
            await conn.close(timeout=2)

    def read(self, *, since=None, project=None, mission_id=None):
        if (
            since
            and len(since) > 10
            and since[-6:-5] == " "
            and since[-3:-2] == ":"
            and ":" in since[:-6]
        ):
            since = since[:-6] + "+" + since[-5:]
        stamp = datetime.fromisoformat(since) if since else None
        if stamp is not None and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return self.run(self._read(stamp, project, mission_id))

    async def _read(self, stamp, project, mission_id):
        conn = await asyncpg.connect(self.dsn, timeout=4, command_timeout=8)
        try:
            rows = await conn.fetch(_READ, stamp, project, mission_id)
            return [
                {
                    **json.loads(r["dimensions"]),
                    **{k: int(r[k]) for k in _COUNTERS},
                    "day": r["bucket"].astimezone(UTC).date().isoformat(),
                }
                for r in rows
            ]
        finally:
            await conn.close(timeout=2)
