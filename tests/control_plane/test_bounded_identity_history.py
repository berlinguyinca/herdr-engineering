"""Private history is replayed faithfully and released only after the complete fold."""

import asyncpg
import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


@pytest.fixture
def live(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    source = PostgresSource(dsn=dsn)
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=run, dsn=dsn))
    try:
        yield repo, source, conn, run
    finally:
        source.close()


def test_ten_thousand_renames_leave_one_head_and_complete_audit_export(live):
    repo, source, conn, run = live
    run(
        conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp)
        SELECT 'id-'||n,n,'agent_identity.updated','agent_identity','one',
               jsonb_build_object('identity','one','version',n,'handle','ada','display_name','Ada'),now()
        FROM generate_series(1,10000) n""")
    )
    load_into(repo, source)
    assert len(repo._agent_identity_history) <= 1
    assert repo._agent_identity_counts == {"one": 10000}
    assert repo.agent_identities.get("one")["version"] == 10000
    assert repo.recent_events() == []
    backup = repo.export_state()
    assert len(backup["agent_identity_history"]) == 10000
    restored = ControlPlaneRepo()
    restored.import_state(backup)
    assert repo.agent_identities.get("one") == restored.agent_identities.get("one")


def test_live_acknowledged_updates_keep_the_audit_out_of_public_history(live):
    repo, source, conn, run = live
    load_into(repo, source)
    repo.upsert_session("one", name="Ada")
    first = repo.get_session("one")
    repo.rename_agent("one", "Grace", first["name_version"])
    assert repo._agent_identity_counts == {"one": 2}
    assert len(repo._agent_identity_history) <= 1
    backup = repo.export_state()
    assert len(backup["agent_identity_history"]) == 2
    assert not any(e["entity_type"] == "agent_identity" for e in repo.recent_events())
    restored = ControlPlaneRepo()
    restored.import_state(backup)
    assert restored.get_session("one")["display_name"] == "Grace"


def seed_collab(conn, run):
    run(
        conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,
                       source_timestamp,ingest_timestamp)
        SELECT 'c-'||n,n,'example','collab','log',
               jsonb_build_object('org_id','o','correlation_id','c','created_at','2026-10-01T00:00:00+00:00'),
               '2026-10-01T00:00:00Z','2026-10-01T00:00:00Z' FROM generate_series(1,1000) n""")
    )


def test_collab_is_loaded_once_at_the_recovered_frontier(live):
    repo, source, conn, run = live
    seed_collab(conn, run)
    load_into(repo, source)
    assert len(repo._collab_replay) <= 1
    assert repo._collab_count == 1000
    assert repo.recent_events() == []
    rows = repo.take_collab_replay()
    assert [r["sequence"] for r in rows] == list(range(1, 1001))
    assert repo.take_collab_replay() == []


def test_mutated_collaboration_log_refuses_partial_replay(live):
    repo, source, conn, run = live
    seed_collab(conn, run)
    load_into(repo, source)
    run(conn.execute("DELETE FROM fabric_events WHERE event_id='c-4'"))
    with pytest.raises(ValueError, match="changed"):
        list(repo.take_collab_replay())


def test_audit_refuses_a_missing_head_even_if_a_new_row_takes_its_place(live):
    repo, source, conn, run = live
    load_into(repo, source)
    repo.upsert_session("one", name="Ada")
    repo.get_session("one")
    run(
        conn.execute("UPDATE fabric_events SET event_id='other' WHERE entity_type='agent_identity'")
    )
    with pytest.raises(ValueError, match="history changed"):
        repo.export_state()


def test_export_includes_intermediate_renames_from_an_independent_writer(live):
    from herdr_engineering.control_plane.agent_identity import AgentIdentityVersionConflict

    first, source, conn, run = live
    first.upsert_session("one", name="Ada")
    first.get_session("one")
    load_into(first, source)
    dsn = source._dsn
    second_conn = run(asyncpg.connect(dsn))
    other = PostgresSource(dsn=dsn)
    try:
        second = ControlPlaneRepo(sink=DurableEventSink(dsn=dsn, conn=second_conn, run=run))
        load_into(second, other)
        second.rename_agent("one", "Barbara", 1)
        second.rename_agent("one", "Grace", 2)
        run(
            conn.execute(
                "UPDATE fabric_events SET evidence_refs='null'::jsonb WHERE entity_type='agent_identity' AND payload->>'version'='3'"
            )
        )
        with pytest.raises(AgentIdentityVersionConflict):
            first.rename_agent("one", "Sophie", 1)
        backup = first.export_state()
        assert [e["payload"]["version"] for e in backup["agent_identity_history"]] == [1, 2, 3]
        restored = ControlPlaneRepo()
        restored.import_state(backup)
        assert restored.get_session("one")["display_name"] == "Grace"
    finally:
        run(second_conn.close())
        other.close()


def test_checkpoint_tail_preserves_null_receipts_and_detects_altered_identity_prefix(live):
    repo, source, conn, run = live
    repo.upsert_session("one", name="Ada")
    repo.get_session("one")
    repo.rename_agent("one", "Grace", 1)
    seed_collab(conn, run)
    run(
        conn.execute(
            "UPDATE fabric_events SET evidence_refs='null'::jsonb WHERE entity_type IN ('collab','agent_identity')"
        )
    )
    publisher = PostgresSource(dsn=source._dsn, checkpoint_publish=True)
    try:
        load_into(ControlPlaneRepo(), publisher)
    finally:
        publisher.close()
    repo.upsert_session("two", name="Barbara")
    load_into(repo, source)
    assert source.recovery_info["mode"] == "checkpoint"
    assert source.recovery_info["tail_events"] > 0
    assert len(list(repo.take_collab_replay())) == 1000
    assert len(repo.export_state()["agent_identity_history"]) >= 2
    run(
        conn.execute("""UPDATE fabric_events SET payload=payload||'{"extra":"changed"}'::jsonb
                      WHERE entity_type='agent_identity' AND entity_id='one' AND payload->>'version'='1'""")
    )
    with pytest.raises(ValueError, match="history changed"):
        repo.export_state()
