"""Snapshot continuity after journal removal on an isolated PostgreSQL instance."""

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource
from herdr_engineering.control_plane.inspector import InspectorStore
from herdr_engineering.control_plane.inspector_snapshot import SnapshotWriter, apply_to_store
from herdr_engineering.control_plane.projection_replay import _stored_snapshot
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


def test_table_snapshot_boot_and_rebuild_without_journal(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    assert repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 23})["accepted"]
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written (1 events")
    run(conn.execute("DELETE FROM fabric_events WHERE entity_type='inspector'"))
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    row, watermark = run(source._inspector_snapshot_row(conn))
    assert watermark is not None and row["covered_count"] == 1
    assert run(_stored_snapshot(conn, tables=True)) is not None
    assert run(_stored_snapshot(conn)) is None
    restored = InspectorStore()
    assert apply_to_store(restored, row, []) == "snapshot"
    assert restored.replay_count == 1
    run(conn.execute("DELETE FROM inspector_snapshots"))
    cold = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert run(cold.tick(conn)).startswith("written (1 events")
    run(conn.execute("DELETE FROM inspector_events"))
    assert run(source._inspector_snapshot_row(conn))[1] is None
    assert run(_stored_snapshot(conn, tables=True)) is None


def test_cold_streaming_replay_and_legacy_fallback(database):
    from herdr_engineering.control_plane.projection_replay import Progress, _hydrate_inspector

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 13})
    run(conn.execute("DELETE FROM fabric_events WHERE entity_type='inspector'"))
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    assert len(run(source._fetch_backfill(2**63 - 1))) == 1
    cold = run(_hydrate_inspector(conn, InspectorStore, Progress(), 10, True, tables=True))
    assert cold.replay_count == 1
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 7})
    run(conn.execute("DELETE FROM fabric_events WHERE entity_type='inspector'"))
    warm = run(_hydrate_inspector(conn, InspectorStore, Progress(), 10, True, tables=True))
    assert warm.replay_count == 2


def test_unmirrored_journal_cannot_be_silently_dropped(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 9})
    result = run(SnapshotWriter(InspectorStore, settle=0, tables=True).tick(conn))
    assert result.startswith("failed")
    assert not run(conn.fetchval("SELECT count(*) FROM inspector_snapshots"))


@pytest.mark.parametrize("tail", [True, False])
def test_full_boot_accepts_table_snapshot_and_replays_missing_tail(database, caplog, tail):
    import logging

    from herdr_engineering.control_plane.bridge import _load_full_into

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 15})
    writer = SnapshotWriter(lambda: ControlPlaneRepo().inspector, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written")
    if tail:
        repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 6})
    run(conn.execute("DELETE FROM fabric_events WHERE entity_type='inspector'"))
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    restored = ControlPlaneRepo()
    caplog.set_level(logging.INFO)
    _load_full_into(restored, source)
    assert "boot inspector replay: snapshot (" in caplog.text
    assert restored.inspector.export_state()["sessions"][0]["usage_totals"]["input_tokens"] == (
        21 if tail else 15
    )


def test_table_snapshot_keeps_global_and_session_preferences(database):
    from herdr_engineering.control_plane.projection_replay import Progress, _hydrate_inspector

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.set_prefs({"max_events_per_session": 99})
    repo.inspector.set_prefs({"max_events_per_session": 27}, session_id="s1")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 13})
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written (3 events")
    run(conn.execute("DELETE FROM fabric_events WHERE event_type='inspector.usage'"))
    for snapshots in (True, False):
        rebuilt = run(
            _hydrate_inspector(conn, InspectorStore, Progress(), 10, snapshots, tables=True)
        )
        assert rebuilt.get_prefs() == repo.inspector.get_prefs()
        assert rebuilt.get_prefs("s1") == repo.inspector.get_prefs("s1")
        assert rebuilt.replay_count == 3


def test_refused_table_snapshot_does_not_duplicate_loaded_envelopes(database):
    from herdr_engineering.control_plane.bridge import _load_full_into

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 15})
    run(
        conn.execute(
            "UPDATE fabric_events SET source='pi',source_sequence=1 WHERE entity_type='inspector'"
        )
    )
    writer = SnapshotWriter(lambda: ControlPlaneRepo().inspector, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written")
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    restored = ControlPlaneRepo(inspector_limits={"max_total_bytes": 2_000_000})
    _load_full_into(restored, source)
    assert restored.inspector.replay_count == 1


def test_duplicate_preference_in_a_restored_archive_counts_once(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.set_prefs({"max_events_per_session": 27}, session_id="s1")
    columns = "event_id,entity_type,entity_id,event_type,payload,sequence,ingest_timestamp,source_timestamp"
    run(
        conn.execute(
            f"INSERT INTO fabric_events_archive ({columns}) SELECT {columns} FROM fabric_events"
        )
    )
    writer = SnapshotWriter(InspectorStore, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written (1 events")
    assert run(_stored_snapshot(conn, tables=True)) is not None


def test_incomplete_table_coverage_refuses_full_boot(database):
    from herdr_engineering.control_plane.bridge import _load_full_into

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 15})
    run(conn.execute("UPDATE inspector_events SET sequence=NULL"))
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    with pytest.raises(ValueError, match="unambiguous replay keys"):
        _load_full_into(ControlPlaneRepo(), source)


def test_real_v2_receipts_and_detail_survive_a_rebuild(database):
    from herdr_engineering.control_plane.bridge import _load_full_into
    from herdr_engineering.control_plane.ingest import IngestService
    from tests.control_plane.test_envelope_v2 import PRINCIPAL

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    event = {
        "schema_version": 2,
        "event_id": "i0",
        "source": "pi",
        "source_sequence": 0,
        "entity_type": "inspector",
        "entity_id": "s1",
        "event_type": "inspector.usage",
        "payload": {"kind": "usage", "input_tokens": 14},
    }
    IngestService(repo).ingest(event, PRINCIPAL)
    writer = SnapshotWriter(lambda: ControlPlaneRepo().inspector, settle=0, tables=True)
    assert run(writer.tick(conn)).startswith("written")
    run(conn.execute("DELETE FROM fabric_events WHERE entity_type='inspector' AND source IS NULL"))
    source = PostgresSource(conn, run=run, inspector_snapshots=True, inspector_tables=True)
    restored = ControlPlaneRepo()
    _load_full_into(restored, source)
    assert IngestService(restored).ingest(event, PRINCIPAL)["envelope"]["duplicate"]
    assert restored.inspector.export_state()["sessions"][0]["usage_totals"]["input_tokens"] == 14


def test_periodic_refresh_publishes_with_table_policy(database):
    from herdr_engineering.control_plane.projection_refresh import ProjectionRefresh

    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="tables")
    repo.inspector.ingest("s1", {"kind": "usage", "input_tokens": 10})
    ProjectionRefresh(dsn, inspector_tables=True, inspector_snapshots=True)._pass()
    assert run(conn.fetchval("SELECT count(*) FROM projection_checkpoints")) == 1
