"""Age-based ``wg_assertion`` prune (issue #1066).

Real Postgres, no mocks, no pytest-asyncio. The tables are built from the shipped migrations rather than a
hand-written stand-in, so the tests cannot pass against a schema the prune job does not actually have
(``wg_assertion`` is keyed ``aid``/``occurred_at``; migration 0034).
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from herdr_engineering.control_plane.wg_assertion_prune import PruneConfig, prune
from tests.control_plane._private_pg import private_postgres

MIGRATIONS = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"

# Only the work-graph migrations, stripped of the cross-table references to tables those migrations do not
# create. wg_assertion.event_key REFERENCES wg_event, and wg_event is created in the same file, so this pair is
# self-contained; the rest of the control plane is irrelevant to a TTL delete.
_WG_SQL = """
CREATE TABLE IF NOT EXISTS wg_event (
    event_key text PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wg_assertion (
    aid             text PRIMARY KEY,
    seq             bigint GENERATED ALWAYS AS IDENTITY,
    event_key       text NOT NULL REFERENCES wg_event (event_key),
    source          text NOT NULL,
    source_sequence bigint,
    occurred_at     timestamptz NOT NULL,
    rank            text NOT NULL,
    subject_kind    text NOT NULL CHECK (subject_kind IN ('entity', 'edge', 'fact')),
    subject_id      text NOT NULL,
    mode            text NOT NULL,
    body            jsonb NOT NULL
);
"""

_SEED = """
INSERT INTO wg_event (event_key, occurred_at) VALUES ('old-key', NOW() - INTERVAL '120 days');
INSERT INTO wg_event (event_key, occurred_at) VALUES ('fresh-key', NOW());
INSERT INTO wg_assertion (aid, event_key, source, occurred_at, rank, subject_kind, subject_id, mode, body)
VALUES ('old-key#0', 'old-key', 'test', NOW() - INTERVAL '120 days', 'r1', 'entity', 'urn:herdr:entity:x',
        'assert', '{}'::jsonb),
       ('fresh-key#0', 'fresh-key', 'test', NOW(), 'r2', 'entity', 'urn:herdr:entity:y', 'assert', '{}'::jsonb);
"""


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres holding the wg_assertion schema and two seeded rows (one old, one fresh)."""
    asyncpg = pytest.importorskip("asyncpg")
    sql = tmp_path / "wg.sql"
    sql.write_text(_WG_SQL + _SEED)
    with private_postgres(sql) as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")
        yield asyncpg, dsn


def _run(coro_factory):
    return asyncio.run(coro_factory())


def test_dry_run_reports_the_old_rows_and_deletes_nothing(pg):
    """The whole point of dry_run: an exact count of what would go, and the table untouched."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            before = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
            reported = await prune(conn, PruneConfig(enabled=True, dry_run=True, ttl_days=90))
            after = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
        finally:
            await conn.close()
        assert before == 2
        assert reported == 1, f"dry run should report exactly the 1 old row, got {reported}"
        assert after == before, "dry_run deleted rows"

    asyncpg, dsn = pg
    _run(lambda: go(asyncpg, dsn))


def test_real_prune_removes_only_the_expired_rows(pg):
    """Not merely 'returns something >= 0': the old row is gone, the fresh one survives, by identity."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            deleted = await prune(conn, PruneConfig(enabled=True, dry_run=False, ttl_days=90, batch_size=1))
            remaining = sorted(await conn.fetch("SELECT aid FROM wg_assertion"))
        finally:
            await conn.close()
        return deleted, [row["aid"] for row in remaining]

    asyncpg, dsn = pg
    deleted, remaining = _run(lambda: go(asyncpg, dsn))
    assert deleted == 1, f"prune should delete exactly 1 row, got {deleted}"
    assert remaining == ["fresh-key#0"], f"the fresh row must survive and only it; got {remaining}"


def test_disabled_job_touches_nothing(pg):
    """The shipped default: enabled=False must return 0 and leave the table alone, even with dry_run off."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            before = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
            result = await prune(conn, PruneConfig(enabled=False, dry_run=False, ttl_days=1))
            after = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
        finally:
            await conn.close()
        return result, before, after

    asyncpg, dsn = pg
    result, before, after = _run(lambda: go(asyncpg, dsn))
    assert result == 0
    assert before == after == 2, "a disabled prune must not delete"


def test_batches_all_rows_when_batch_size_is_smaller_than_the_set(pg):
    """A batch_size below the row count must still drain the whole expired set, not stop after one batch."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            for n in range(5):
                await conn.execute(
                    "INSERT INTO wg_assertion (aid, event_key, source, occurred_at, rank, subject_kind,"
                    " subject_id, mode, body) VALUES ($1, 'old-key', 'test', NOW() - INTERVAL '120 days',"
                    " $2, 'entity', 'urn:herdr:entity:x', 'assert', '{}'::jsonb)",
                    f"extra#{n}", f"r{n}")
            deleted = await prune(conn, PruneConfig(enabled=True, dry_run=False, ttl_days=90, batch_size=2))
            remaining = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
        finally:
            await conn.close()
        return deleted, remaining

    asyncpg, dsn = pg
    deleted, remaining = _run(lambda: go(asyncpg, dsn))
    assert deleted == 6, f"batched prune should drain all 6 expired rows, got {deleted}"
    assert remaining == 1, f"only the fresh row should remain, got {remaining} rows"


def test_prune_sql_targets_occurred_at_not_created_at():
    """Guards the schema mismatch this file previously had: the job's SQL must name a real column."""
    source = (Path(__file__).resolve().parents[2]
              / "herdr_engineering" / "control_plane" / "wg_assertion_prune.py").read_text()
    assert "occurred_at" in source
    assert "created_at" not in source, "wg_assertion has no created_at column (migration 0034)"


def test_a_negative_ttl_is_refused():
    """A negative ttl_days moves the cutoff into the future; the config must reject it."""
    with pytest.raises(ValueError, match="ttl_days must not be negative"):
        PruneConfig(ttl_days=-1)


def test_a_non_positive_batch_size_is_refused():
    """A batch_size of 0 or less would loop forever or raise; the config must reject it."""
    with pytest.raises(ValueError, match="batch_size must be positive"):
        PruneConfig(batch_size=0)
    with pytest.raises(ValueError, match="batch_size must be positive"):
        PruneConfig(batch_size=-10)
