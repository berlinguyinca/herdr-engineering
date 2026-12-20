"""Idempotent usage rollup writer (issue #1046).

Real Postgres, no mocks, no pytest-asyncio. The schema is created by applying the SHIPPED migrations (0057 and
its predecessors) through ``Migrator``, so these tests cannot drift from the table they claim to exercise:
``inspector_rollup`` has a ``count`` column and no ``tokens_in``/``tokens_out``/``cost_usd``, ``rollup_seen`` is
keyed on a ``uuid``, and ``inspector_events`` is day-partitioned on ``ingest_time`` with no ``day`` column.
"""
from __future__ import annotations

import asyncio
import tempfile
import uuid
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.inspector_rollup import apply_event
from tests.control_plane._private_pg import private_postgres

MIGRATION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"

# Only what the rollup needs. Migrator.apply() takes the whole directory, so a copy holding just 0057 keeps the
# test fast without hand-writing the DDL: the file is applied byte-for-byte as shipped.
_ROLLUP_MIGRATIONS = "0057_inspector_telemetry_tables.sql"


def _event(event_id, when="2026-12-17T10:00:00+00:00", **overrides):
    event = {"event_id": str(uuid.uuid4()), "occurred_at": when, "session_id": "session-abc",
             "agent_id": "agent-xyz", "model": "claude-sonnet-4.5", "tool": "read", "kind": "tool"}
    event.update(overrides)
    return event


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres carrying migration 0057, applied through the real Migrator.

    The whole test body runs inside one event loop (``run``), because an asyncpg connection is bound to the loop
    that created it and a second ``asyncio.run()`` would find it attached to a dead one.
    """
    asyncpg = pytest.importorskip("asyncpg")

    # One loop for the whole test: an asyncpg connection is bound to the loop that created it, so opening a fresh
    # loop per call would find every later query attached to a closed one.
    loop = asyncio.new_event_loop()

    def run(coro):
        return loop.run_until_complete(coro)

    try:
        with tempfile.TemporaryDirectory(prefix="rollup-mig-") as tmp:
            rollup_dir = Path(tmp)
            (rollup_dir / _ROLLUP_MIGRATIONS).write_text(
                (MIGRATION_DIR / _ROLLUP_MIGRATIONS).read_text(), encoding="utf-8")
            with private_postgres() as dsn:
                if dsn is None:
                    pytest.skip("no postgres binaries and no docker")
                conn = run(_migrate(asyncpg, dsn, rollup_dir))
                try:
                    yield run, conn, dsn
                finally:
                    run(_close(conn))
    finally:
        loop.close()


async def _close(conn):
    """asyncpg's ``close()`` is a coroutine; ``run`` needs one, not the bound method."""
    await conn.close()


async def _migrate(asyncpg, dsn, rollup_dir):
    """Connect and apply the shipped 0057 through the real Migrator, so the schema is never hand-written."""
    conn = await asyncpg.connect(dsn)
    try:
        await Migrator(conn).apply(str(rollup_dir))
        return conn
    except Exception:
        await conn.close()
        raise


def _counts(conn, *, day, session_id):
    """One rollup row by (day, session). ``day`` is an ISO string here and cast in SQL; asyncpg wants a date
    object for a DATE parameter, which is what the writer itself passes."""
    return conn.fetchrow(
        "SELECT count FROM inspector_rollup WHERE day = $1::text::date AND session_id = $2", day, session_id)


def test_apply_counts_one_and_ignores_the_redelivery(pg):
    """Same event_id twice: True then False, and the counter is exactly 1, not 2."""
    run, conn, dsn = pg

    async def go(conn):
        event = _event("evt-001")
        first = await apply_event(conn, event)
        second = await apply_event(conn, event)
        row = await _counts(conn, day="2026-12-17", session_id="session-abc")
        seen = await conn.fetchval("SELECT COUNT(*) FROM rollup_seen WHERE event_id = $1", event["event_id"])
        return first, second, row["count"] if row else None, seen

    first, second, count, seen = run(go(conn))
    assert first is True
    assert second is False, "a redelivered event_id must be reported as already seen"
    assert count == 1, f"redelivery double counted; got {count}"
    assert seen == 1


def test_distinct_events_accumulate_on_the_same_key(pg):
    """Different event_ids sharing a rollup key increment one row; the key is the aggregate, not the event."""
    run, conn, dsn = pg

    async def go(conn):
        for n in range(3):
            assert await apply_event(conn, _event(f"evt-{n}")) is True
        return await _counts(conn, day="2026-12-17", session_id="session-abc")

    row = run(go(conn))
    assert row["count"] == 3, f"three distinct events should total 3, got {row['count']}"


def test_concurrent_apply_of_one_event_counts_once(pg):
    """Two independent connections racing the same event_id: exactly one wins, and the count is 1.

    This is the case the previous read-then-write implementation got wrong: both callers could pass the
    existence check before either inserted.
    """
    asyncpg = pytest.importorskip("asyncpg")
    run, conn, dsn = pg
    event = _event("evt-concurrent")

    async def go(asyncpg, dsn, conn):
        other = await asyncpg.connect(dsn)  # a genuinely second connection, not a second call on the same one
        try:
            results = await asyncio.gather(apply_event(conn, event), apply_event(other, event),
                                          return_exceptions=True)
            row = await _counts(conn, day="2026-12-17", session_id="session-abc")
        finally:
            await other.close()
        return results, row["count"] if row else None

    results, count = run(go(asyncpg, dsn, conn))
    won = [r for r in results if r is True]
    assert len(won) == 1, f"exactly one apply must win the race; got {results}"
    assert count == 1, f"the race double counted; got {count}"


def test_rollup_survives_detail_deletion(pg):
    """The point of a rollup: after the detail rows are gone, the aggregate still stands."""
    run, conn, dsn = pg

    async def go(conn):
        event = _event("evt-survive")
        await apply_event(conn, event)
        await conn.execute(
            "INSERT INTO inspector_events (event_id, ingest_time, session_id, agent_id, model_id, tool_name,"
            " event_kind, payload) VALUES ($1, NOW(), 'session-abc', 'agent-xyz', 'claude-sonnet-4.5',"
            " 'read', 'tool', '{}'::jsonb)", event["event_id"])
        detail = await conn.fetchval(
            "SELECT COUNT(*) FROM inspector_events WHERE event_id = $1", event["event_id"])
        await conn.execute("DELETE FROM inspector_events WHERE event_id = $1", event["event_id"])
        gone = await conn.fetchval(
            "SELECT COUNT(*) FROM inspector_events WHERE event_id = $1", event["event_id"])
        row = await _counts(conn, day="2026-12-17", session_id="session-abc")
        return detail, gone, row["count"] if row else None

    detail, gone, count = run(go(conn))
    assert detail == 1, "the detail row was never inserted, so the test proves nothing"
    assert gone == 0, "the detail delete did not take effect"
    assert count == 1, f"deleting the detail must not remove the rollup; got {count}"


def test_missing_event_id_is_rejected(pg):
    """A malformed event must fail loudly rather than silently landing under a shared key."""
    run, conn, dsn = pg

    async def go(conn):
        with pytest.raises(ValueError):
            await apply_event(conn, {"occurred_at": "2026-12-17T10:00:00+00:00"})

    run(go(conn))


def test_missing_timestamp_is_rejected(pg):
    """Without a time there is no day bucket; guessing one would misfile the event."""
    run, conn, dsn = pg

    async def go(conn):
        with pytest.raises(ValueError):
            await apply_event(conn, {"event_id": str(uuid.uuid4())})

    run(go(conn))


def test_backfill_lands_in_the_events_own_day(pg):
    """A late event for a past day buckets by its own time, not by when it was ingested."""
    run, conn, dsn = pg

    async def go(conn):
        await apply_event(conn, _event("evt-late", when="2026-01-05T23:30:00+00:00"))
        row = await _counts(conn, day="2026-01-05", session_id="session-abc")
        today = await conn.fetchval(
            "SELECT COUNT(*) FROM inspector_rollup WHERE day <> '2026-01-05'::date")
        return row["count"] if row else None, today

    count, today = run(go(conn))
    assert count == 1, f"the backfilled event should land on its own day; got {count}"
    assert today == 0, f"the backfilled event also landed on today: {today} other rows"


def test_nullable_dimensions_merge_with_missing(pg):
    run, conn, _ = pg
    event = _event("nullable", session_id=None, model=None, tool=None, agent_id=None)
    assert run(apply_event(conn, event))
    assert run(_counts(conn, day="2026-12-17", session_id=""))["count"] == 1


def test_rollup_day_is_utc_across_offsets(pg):
    run, conn, _ = pg
    assert run(apply_event(conn, _event("utc", when="2026-12-16T22:05:00-08:00")))
    assert run(_counts(conn, day="2026-12-17", session_id="session-abc"))["count"] == 1


def test_journal_identity_and_usage_totals(pg):
    run, conn, _ = pg
    event = {"event_id": "event_live", "actor": {"id": "alice"}, "entity_id": "s",
             "event_type": "inspector.usage", "source_timestamp": "2026-01-01T00:00:00Z",
             "payload": {"kind": "usage", "agent_id": "a", "model": "m", "input_tokens": 100,
                         "output_tokens": 5, "cache_read_tokens": 3, "reasoning_tokens": 2}}
    assert run(apply_event(conn, event))
    assert not run(apply_event(conn, event))
    assert run(apply_event(conn, {**event, "actor": {"id": "bob"}}))
    assert tuple(run(conn.fetchrow(
        "SELECT count, input_tokens, output_tokens, cache_read_tokens, reasoning_tokens "
        "FROM inspector_rollup WHERE session_id='s' AND model_id='m' AND agent_id='a'"))) == (2, 200, 10, 6, 4)
