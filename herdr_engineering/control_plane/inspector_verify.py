"""Compare an isolated inspector backfill with its sources in one consistent snapshot."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from asyncpg import Connection

from .inspector_backfill import _TYPES


@dataclass(frozen=True)
class VerifyReport:
    ok: bool
    sample: tuple[str, ...]
    counts: dict[str, int]
    seed: int
    backfill_at: datetime | None


# The journal and archive are disjoint by construction (archive moves in one transaction).
# An overlap is an anomaly. Do not quietly drop duplicate identities before checking counts.
_SOURCE = """
    SELECT coalesce(actor->>'id','') actor_id, event_id, coalesce(nullif(session_id,''),entity_id) sid,
           source_timestamp, ingest_timestamp, sequence, payload
    FROM {table}
    WHERE entity_type='inspector' AND entity_id IS NOT NULL AND entity_id<>''
      AND event_type=ANY($1::text[])
"""
_ROWS = " UNION ALL ".join(
    _SOURCE.format(table=t) for t in ("fabric_events", "fabric_events_archive")
)


def _tokens(field: str) -> str:
    # Match apply_event: reject boolean, fractional and negative values as counts.
    return f"""sum(CASE WHEN payload->>'kind'='usage' AND jsonb_typeof(payload->'{field}')='number'
        AND payload->>'{field}' ~ '^[0-9]+$' THEN (payload->>'{field}')::numeric ELSE 0 END) AS {field}"""


_TOTALS = ", ".join(
    _tokens(key)
    for key in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens")
)
_COMPARE = f"""
WITH source AS ({_ROWS}), expected AS (
    SELECT (source_timestamp AT TIME ZONE 'UTC')::date AS day, sid AS session_id,
           coalesce(payload->>'agent_id','') AS agent_id, coalesce(payload->>'model','') AS model_id,
           coalesce(payload->>'tool','') AS tool_name,payload->>'kind' AS event_kind,
           count(*) AS count, {_TOTALS}
    FROM source GROUP BY 1,2,3,4,5,6
), actual AS (
    SELECT day,session_id,agent_id,model_id,tool_name,event_kind,count,input_tokens,
           output_tokens,reasoning_tokens,cache_read_tokens FROM inspector_rollup
), mismatch AS (
    (TABLE expected EXCEPT ALL TABLE actual) UNION ALL (TABLE actual EXCEPT ALL TABLE expected)
)
SELECT (SELECT coalesce(sum(count),0) FROM expected)::bigint AS source_rows,
       (SELECT count(*) FROM rollup_seen) AS seen_rows,
       (SELECT count(*) FROM mismatch) AS different_buckets
"""

_DETAIL = f"""
WITH source AS ({_ROWS}), recent AS (
    SELECT actor_id,event_id,ingest_timestamp,source_timestamp,sequence,sid,payload
    FROM source WHERE sid=ANY($2::text[]) AND ingest_timestamp >= now()-interval '720 hours'
), detail AS (
    SELECT actor_id,event_id,ingest_time,source_timestamp,sequence,session_id,payload
    FROM inspector_events WHERE session_id=ANY($2::text[]) AND ingest_time >= now()-interval '720 hours'
)
SELECT (SELECT count(*) FROM (TABLE recent EXCEPT ALL TABLE detail) missing) AS missing_detail,
       (SELECT count(*) FROM (TABLE detail EXCEPT ALL TABLE recent) extra) AS extra_detail
"""


async def write_record(conn: Connection, report: VerifyReport) -> None:
    """Record negative results too, so a newer failed check supersedes an old success."""
    await conn.execute(
        """INSERT INTO verification_record(ok,backfill_at,sample_size,seed,counts)
                         VALUES ($1,$2,$3,$4,$5::jsonb)""",
        report.ok,
        report.backfill_at,
        len(report.sample),
        report.seed,
        json.dumps(report.counts),
    )


async def verify(conn: Connection, sample_size: int, seed: int) -> VerifyReport:
    """Compare every rollup bucket plus detailed history for a stable sample of sessions."""
    if type(sample_size) is not int or not 1 <= sample_size <= 10000 or type(seed) is not int:
        raise ValueError("positive sample size up to 10000 and integer seed required")
    async with conn.transaction(isolation="repeatable_read"):
        cursor = await conn.fetchrow(
            "SELECT complete,updated_at FROM inspector_backfill_cursor WHERE singleton FOR SHARE"
        )
        sample = ()
        counts = {}
        ok = False
        if cursor and cursor["complete"]:
            counts = dict(await conn.fetchrow(_COMPARE, _TYPES))
            sessions = await conn.fetch(
                """SELECT session_id FROM inspector_rollup GROUP BY session_id
                ORDER BY hashtextextended(session_id,$1),session_id LIMIT $2""",
                seed,
                sample_size,
            )
            sample = tuple(row["session_id"] for row in sessions)
            counts.update(await conn.fetchrow(_DETAIL, _TYPES, list(sample)))
            ok = bool(
                sample
                and counts["source_rows"] == counts["seen_rows"]
                and not any(
                    counts[k] for k in ("different_buckets", "missing_detail", "extra_detail")
                )
            )
        result = VerifyReport(ok, sample, counts, seed, cursor["updated_at"] if cursor else None)
        await write_record(conn, result)
        return result
