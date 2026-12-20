"""Observe-only retention report (issue #1063).

Real Postgres, no mocks, no pytest-asyncio. Built on the shipped table definitions
(``resource_usage`` from 0001, ``fabric_events_archive`` from 0035, ``wg_assertion`` from 0034) rather than a
hand-written stand-in: the archive table is ``LIKE fabric_events`` plus ``archived_at``, so it has no
``created_at`` column at all, and ``wg_assertion`` is keyed ``occurred_at``.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from herdr_engineering.control_plane.retention_report import RetentionTtls, report
from tests.control_plane._private_pg import private_postgres

MODULE = Path(__file__).resolve().parents[2] / "herdr_engineering" / "control_plane" / "retention_report.py"

# resource_usage (migration 0001): occurred_at is the TTL column.
# fabric_events_archive (migration 0035): LIKE fabric_events + archived_at; there is no created_at.
# wg_assertion (migration 0034): occurred_at is NOT NULL and has no default.
_SQL = """
CREATE TABLE resource_usage (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    kind        text,
    value       double precision
);

CREATE TABLE fabric_events (
    event_id           text NOT NULL,
    sequence           bigint NOT NULL,
    event_type         text NOT NULL,
    source_timestamp   timestamptz NOT NULL,
    ingest_timestamp   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE fabric_events_archive (
    entity_type text,
    LIKE fabric_events INCLUDING DEFAULTS,
    archived_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE wg_assertion (
    aid         text PRIMARY KEY,
    event_key   text NOT NULL,
    source      text NOT NULL,
    occurred_at timestamptz NOT NULL,
    rank        text NOT NULL,
    subject_kind text NOT NULL,
    subject_id  text NOT NULL,
    mode        text NOT NULL,
    body        jsonb NOT NULL
);
"""

# Five aged rows per table (40, 50, 60, 70, 80 days) and three fresh ones in resource_usage only, so a 30-day
# TTL splits each table unambiguously: 5 aged vs 0 fresh in the archive and wg_assertion, 5 vs 3 in telemetry.
_SEED = """
INSERT INTO resource_usage (occurred_at, kind)
SELECT NOW() - (d || ' days')::interval, 'cpu' FROM generate_series(40, 80, 10) d;
INSERT INTO resource_usage (occurred_at, kind)
SELECT NOW() - (d || ' days')::interval, 'cpu' FROM generate_series(1, 3) d;

INSERT INTO fabric_events_archive (event_id, sequence, event_type, source_timestamp, archived_at)
SELECT 'e' || d, d, 'test', NOW() - (d || ' days')::interval, NOW() - (d || ' days')::interval
FROM generate_series(40, 80, 10) d;

INSERT INTO fabric_events_archive (event_id, sequence, event_type, entity_type, source_timestamp, archived_at)
VALUES ('protected', 200, 'inspector.usage', 'inspector', NOW(), NOW() - interval '60 days');

INSERT INTO wg_assertion (aid, event_key, source, occurred_at, rank, subject_kind, subject_id, mode, body)
SELECT 'a' || d, 'k', 'test', NOW() - (d || ' days')::interval, 'r', 'entity', 'urn:herdr:entity:x',
       'assert', '{}'::jsonb
FROM generate_series(40, 80, 10) d;
"""


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres with the three retention tables seeded above."""
    asyncpg = pytest.importorskip("asyncpg")
    sql = tmp_path / "retention.sql"
    sql.write_text(_SQL + _SEED)
    with private_postgres(sql) as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")
        yield asyncpg, dsn


def test_report_is_observe_only_no_delete_statement():
    """The module must never issue a delete: its contract is to count, nothing more."""
    source = MODULE.read_text()
    assert not re.search(r"^\s*DELETE\s+FROM\s+", source, re.IGNORECASE | re.MULTILINE), (
        "retention_report.py must not contain DELETE FROM (observe-only)"
    )
    assert not re.search(r"\bTRUNCATE\b", source, re.IGNORECASE), "retention_report.py must not TRUNCATE"


def test_counts_aged_rows_per_table_and_deletes_nothing(pg):
    """Exact per-table counts at a 30-day TTL, and every seeded row still present afterwards."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            counts = await report(conn, RetentionTtls(telemetry_days=30, archive_days=30,
                                                      wg_assertion_days=30))
            remaining = {
                "resource_usage": await conn.fetchval("SELECT COUNT(*) FROM resource_usage"),
                "fabric_events_archive": await conn.fetchval("SELECT COUNT(*) FROM fabric_events_archive"),
                "wg_assertion": await conn.fetchval("SELECT COUNT(*) FROM wg_assertion"),
            }
        finally:
            await conn.close()
        return counts, remaining

    asyncpg, dsn = pg
    counts, remaining = asyncio.run(go(asyncpg, dsn))
    assert counts == {"resource_usage": 5, "fabric_events_archive": 5, "wg_assertion": 5}, counts
    assert remaining == {"resource_usage": 8, "fabric_events_archive": 6, "wg_assertion": 5}, (
        "an observe-only report must leave every row in place"
    )


def test_ttl_bound_is_inclusive_of_the_boundary(pg):
    """A TTL that excludes nothing returns 0 for every table, not a stale or wrong number."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            return await report(conn, RetentionTtls(telemetry_days=3650, archive_days=3650,
                                                    wg_assertion_days=3650))
        finally:
            await conn.close()

    asyncpg, dsn = pg
    counts = asyncio.run(go(asyncpg, dsn))
    assert counts == {"resource_usage": 0, "fabric_events_archive": 0, "wg_assertion": 0}, counts


def test_unset_ttl_is_absent_from_the_report_not_zero(pg):
    """An operator who configures only one TTL must not be told the other tables are clean."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            return await report(conn, RetentionTtls(telemetry_days=30))
        finally:
            await conn.close()

    asyncpg, dsn = pg
    counts = asyncio.run(go(asyncpg, dsn))
    assert "resource_usage" in counts
    assert "fabric_events_archive" not in counts, "an unconfigured TTL must not appear as a zero count"
    assert "wg_assertion" not in counts
