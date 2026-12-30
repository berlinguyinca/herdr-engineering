"""Backfill on a fresh PostgreSQL database with the shipped journal and archive schema."""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.inspector_backfill import BackfillConfig, run, run_batch
from tests.control_plane._private_pg import private_postgres


@pytest.fixture
def connection():
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("requires local PostgreSQL tools")
        with asyncio.Runner() as loop:
            conn = loop.run(asyncpg.connect(dsn))
            try:
                loop.run(
                    Migrator(conn).apply(
                        str(Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations")
                    )
                )
                yield conn, loop.run
            finally:
                loop.run(conn.close())


async def seed(conn):
    for table, eid, actor, days, tokens in [
        ("fabric_events", "a", "x", 1, 3),
        ("fabric_events", "a", "y", 1, 5),
        ("fabric_events", "b", "x", 90, 7),
        ("fabric_events_archive", "c", "x", 10, 11),
        ("fabric_events_archive", "d", "x", 60, 13),
    ]:
        await conn.execute(
            f"""INSERT INTO {table}
           (event_id, actor, sequence, entity_type, entity_id, event_type, payload, source_timestamp, ingest_timestamp)
           VALUES($1,$2,1,'inspector','s1','inspector.usage',$3,now()-interval '100 days',now()-$4*interval '24 hours')""",
            eid,
            json.dumps({"id": actor}),
            json.dumps({"kind": "usage", "input_tokens": tokens}),
            days,
        )
    await conn.execute("""INSERT INTO fabric_events(event_id,sequence,entity_type,entity_id,event_type,source_timestamp)
        VALUES ('p',2,'inspector','s1','inspector.preferences',now()),('q',1,'service','s2','ServiceCreated',now())""")


def test_defaults_and_limits():
    cfg = BackfillConfig()
    assert cfg.enabled is False and cfg.dry_run is True
    for bad in [
        {"batch_size": 0},
        {"enabled": "false"},
        {"dry_run": 0},
        {"max_rows_per_second": -1},
        {"max_rows_per_second": True},
    ]:
        with pytest.raises(ValueError):
            BackfillConfig(**bad)


def test_resume_rate_and_replay(connection):
    conn, call = connection
    call(seed(conn))
    cfg = BackfillConfig(enabled=True, batch_size=1, max_rows_per_second=20)
    assert call(run_batch(conn, BackfillConfig())).scanned == 0
    assert call(run_batch(conn, cfg)).scanned == 1
    for table in [
        "inspector_backfill_cursor",
        "inspector_events",
        "inspector_rollup",
        "rollup_seen",
    ]:
        assert call(conn.fetchval(f"SELECT count(*) FROM {table}")) == 0
    active = replace(cfg, dry_run=False)
    assert call(run_batch(conn, active)).applied == 1
    assert call(conn.fetchval("SELECT last_event_id FROM inspector_backfill_cursor")) == "a"
    start = time.monotonic()
    assert call(run(conn, active)).applied == 4
    assert time.monotonic() - start >= 0.19
    assert call(conn.fetchval("SELECT sum(input_tokens) FROM inspector_rollup")) == 39
    assert call(conn.fetchval("SELECT count(*) FROM inspector_events")) == 3
    assert call(conn.fetchval("SELECT count(*) FROM rollup_seen")) == 5
    assert call(run(conn, active)).applied == 0
    assert call(conn.fetchval("SELECT sum(input_tokens) FROM inspector_rollup")) == 39
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events")) == 5
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events_archive")) == 2


def test_failure_rolls_back_progress(connection):
    conn, call = connection
    call(seed(conn))
    call(conn.execute("ALTER TABLE inspector_events RENAME TO unavailable"))
    with pytest.raises(asyncpg.UndefinedTableError):
        call(run_batch(conn, BackfillConfig(enabled=True, dry_run=False)))
    assert call(conn.fetchval("SELECT count(*) FROM inspector_backfill_cursor")) == 0
    assert call(conn.fetchval("SELECT count(*) FROM rollup_seen")) == 0


def test_invalid_detail_identifies_row_without_advancing(connection):
    conn, call = connection
    call(seed(conn))
    call(conn.execute("UPDATE fabric_events SET payload=NULL WHERE event_id='a'"))
    with pytest.raises(ValueError, match="fabric_events.*event_id=a"):
        call(run_batch(conn, BackfillConfig(enabled=True, dry_run=False)))
    assert call(conn.fetchval("SELECT count(*) FROM inspector_backfill_cursor")) == 0
