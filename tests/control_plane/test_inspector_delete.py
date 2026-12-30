"""Rehearse only against private PostgreSQL and the actual backfill and snapshot writers."""

from dataclasses import replace

import pytest

from herdr_engineering.control_plane.inspector import InspectorStore
from herdr_engineering.control_plane.inspector_backfill import BackfillConfig, run
from herdr_engineering.control_plane.inspector_delete import (
    DeleteConfig,
    run_batch,
    size_by_entity_type,
)
from herdr_engineering.control_plane.inspector_snapshot import SnapshotWriter
from herdr_engineering.control_plane.inspector_verify import verify
from tests.control_plane.test_inspector_backfill import connection as private_db
from tests.control_plane.test_inspector_backfill import seed

connection = private_db
ACTIVE = DeleteConfig(enabled=True, dry_run=False, batch_size=1)
COPY = BackfillConfig(enabled=True, dry_run=False)


async def prepare(conn):
    await seed(conn)
    # Exact table recovery requires unambiguous cursors and replayable detail for every kind.
    await conn.execute("UPDATE fabric_events SET sequence=2 WHERE actor->>'id'='y'")
    for table in ("fabric_events", "fabric_events_archive"):
        await conn.execute(
            f"UPDATE {table} SET ingest_timestamp=now()-interval '3 days' WHERE entity_type='inspector'"
        )
    await conn.execute("DELETE FROM fabric_events WHERE event_id='p'")
    await run(conn, COPY)
    assert (await verify(conn, 5, 1)).ok


def test_disabled_or_unverified_never_mutates(connection):
    conn, call = connection
    assert call(run_batch(conn, DeleteConfig())) == 0
    with pytest.raises(ValueError, match="verification"):
        call(run_batch(conn, ACTIVE))
    call(prepare(conn))
    with pytest.raises(ValueError, match="snapshot"):
        call(run_batch(conn, ACTIVE))
    call(run(conn, COPY))
    with pytest.raises(ValueError, match="verification"):
        call(run_batch(conn, ACTIVE))
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events")) == 4


def test_move_only_identical_verified_rows_journal_before_archive(connection):
    conn, call = connection
    call(prepare(conn))
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert call(writer.tick(conn)).startswith("written")
    sizes = call(size_by_entity_type(conn))
    assert sizes["fabric_events"]["service"]["rows"] == 1
    assert sizes["fabric_events_archive"]["inspector"]["bytes"] > 0
    assert call(run_batch(conn, replace(ACTIVE, dry_run=True))) == 1
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events")) == 4
    for remaining in (2, 1, 0):
        assert call(run_batch(conn, ACTIVE)) == 1
        assert (
            call(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='inspector'"))
            == remaining
        )
        assert call(conn.fetchval("SELECT count(*) FROM fabric_events_archive")) == 2
    assert call(run_batch(conn, replace(ACTIVE, batch_size=2))) == 2
    assert call(run_batch(conn, ACTIVE)) == 0
    assert call(conn.fetchval("SELECT count(*) FROM inspector_events")) == 5
    assert call(conn.fetchval("SELECT event_id FROM fabric_events")) == "q"
    cold = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert call(cold.tick(conn)) == "unchanged"


def test_latest_failed_check_supersedes_success(connection):
    conn, call = connection
    call(prepare(conn))
    call(conn.execute("UPDATE inspector_rollup SET input_tokens=0"))
    assert not call(verify(conn, 5, 2)).ok
    with pytest.raises(ValueError, match="verification"):
        call(run_batch(conn, ACTIVE))
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events_archive")) == 2


def test_a_missing_copy_refuses_the_whole_batch(connection):
    conn, call = connection
    call(prepare(conn))
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert call(writer.tick(conn)).startswith("written")
    call(conn.execute("DELETE FROM inspector_events WHERE event_id='a'"))
    with pytest.raises(ValueError, match="snapshot"):
        call(run_batch(conn, ACTIVE))
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events")) == 4


@pytest.mark.parametrize(
    "config",
    [
        {"enabled": "no"},
        {"dry_run": 0},
        {"batch_size": True},
        {"batch_size": 0},
        {"batch_size": 10001},
    ],
)
def test_unsafe_options_are_rejected(config):
    with pytest.raises(ValueError):
        DeleteConfig(**config)


def test_preserve_unrepresentable_metadata_and_receipts(connection):
    conn, call = connection
    call(prepare(conn))
    assert call(SnapshotWriter(InspectorStore, settle=0, tables=True).tick(conn)).startswith(
        "written"
    )
    call(
        conn.execute("""UPDATE fabric_events SET mission_id='important' WHERE event_id='b';
      UPDATE fabric_events SET actor=actor||'{"role":"member"}'::jsonb WHERE actor->>'id'='y';
      UPDATE fabric_events SET source='pi',source_sequence=1 WHERE event_id='a' AND actor->>'id'='x';
      UPDATE fabric_events_archive SET schema_version=2 WHERE event_id='c';
      UPDATE fabric_events_archive SET payload='{}'::jsonb WHERE event_id='d';
      INSERT INTO fabric_events(event_id,sequence,entity_type,entity_id,event_type,source_timestamp)
        VALUES ('pref',10,'inspector','s1','inspector.preferences',now())""")
    )
    assert call(run_batch(conn, ACTIVE)) == 0
    assert (
        call(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='inspector'")) == 4
    )
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events_archive")) == 2


def test_unknown_journal_metadata_prevents_removal(connection):
    conn, call = connection
    call(prepare(conn))
    assert call(SnapshotWriter(InspectorStore, settle=0, tables=True).tick(conn)).startswith("written")
    for table in ("fabric_events", "fabric_events_archive"):
        call(conn.execute(f"ALTER TABLE {table} ADD COLUMN extra_context text"))
        call(conn.execute(f"UPDATE {table} SET extra_context='keep'"))
    assert call(run_batch(conn, replace(ACTIVE, dry_run=True))) == 0
    assert call(run_batch(conn, ACTIVE)) == 0


def test_json_null_metadata_is_distinct_from_sql_null(connection):
    conn, call = connection
    call(prepare(conn))
    assert call(SnapshotWriter(InspectorStore, settle=0, tables=True).tick(conn)).startswith("written")
    for table in ("fabric_events", "fabric_events_archive"):
        call(conn.execute(f'ALTER TABLE {table} ADD COLUMN "extra context" jsonb'))
    assert call(run_batch(conn, replace(ACTIVE, dry_run=True))) == 1
    for table in ("fabric_events", "fabric_events_archive"):
        call(conn.execute(f"""UPDATE {table} SET "extra context"='null'::jsonb"""))
    assert call(run_batch(conn, replace(ACTIVE, dry_run=True))) == 0
    assert call(run_batch(conn, ACTIVE)) == 0
