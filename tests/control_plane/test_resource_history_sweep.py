import datetime as dt
import json

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.envelope import EnvelopeConflict, SourceLedger
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def test_history_retention_is_opt_in_and_keeps_operational_state():
    clock = [dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp()]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    repo.record_telemetry("host", {"cpu": 3})
    artifact = repo.register_artifact(data=b"old")
    repo.add_resource_usage({"kind": "cpu", "value": 1})
    clock[0] += 366 * 86400
    repo.record_telemetry("host", {"cpu": 4})
    repo.add_resource_usage({"kind": "cpu", "value": 2})
    for enabled in (False, True):
        server = ControlPlaneServer(
            repo, host="127.0.0.1", port=0, allow_open=True, history_retention_enabled=enabled
        )
        try:
            server.sweep_once()
        finally:
            server.shutdown()
        assert len(repo.list_telemetry("host")) == (1 if enabled else 2)
        assert len(repo._resource_usage[(None, "cpu")]) == (1 if enabled else 2)
        assert repo.get_artifact_data(artifact) == (None if enabled else b"old")
        assert repo.get_artifact(artifact)
    repo.add_resource_usage({"kind": "cpu", "value": 3})
    assert len([k for k in repo._events if k[0] == "resource_usage"]) == 2


def test_backdated_usage_expires_from_journal_and_projection():
    from herdr_engineering.control_plane.retention import sweep_history

    repo = ControlPlaneRepo()
    repo.add_resource_usage({"kind": "cpu", "value": 1, "occurred_at": "2020-01-01T00:00:00Z"})
    sweep_history(repo)
    assert not repo._resource_usage
    assert not repo._events


def test_resource_history_prune_keeps_recent_and_operational_rows():
    import asyncio
    from pathlib import Path

    import asyncpg
    import pytest

    from herdr_engineering.control_plane.sink import DurableEventSink
    from tests.control_plane._private_pg import private_postgres

    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("needs PostgreSQL")
        with asyncio.Runner() as runner:
            conn = runner.run(asyncpg.connect(dsn))
            try:
                migration = Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations/0060_resource_retention_cursor.sql"
                runner.run(conn.execute(migration.read_text()))
                runner.run(
                    conn.execute("""
                    CREATE TABLE fabric_events(entity_type text, source_timestamp timestamptz, payload jsonb,
                        actor jsonb, event_id text DEFAULT gen_random_uuid()::text,
                        schema_version int DEFAULT 1, source_sequence bigint);
                    SET TIME ZONE 'America/Los_Angeles';
                    INSERT INTO fabric_events(entity_type, source_timestamp, payload) VALUES
                      ('resource_usage', now(), '{"occurred_at":"January 1, 2020"}'),
                      ('resource_usage', now(), '{"occurred_at":"2020-12-31T23:30:00"}'),
                      ('resource_usage', now(), '{"occurred_at":"2020-01-01T00:00:00Z"}'),
                      ('resource_usage', now(), '{}'),
                      ('mission', '2020-01-01', '{}');
                """)
                )
                sink = DurableEventSink(dsn=dsn, run=runner.run)
                runner.run(conn.execute("""
                    INSERT INTO fabric_events(entity_type, source_timestamp, payload, event_id)
                    SELECT 'resource_usage', '2019-01-01', '{}', 'old-' || n FROM generate_series(1,1001) n
                """))
                cutoff = dt.datetime(2021, 1, 1, tzinfo=dt.UTC)
                removed = sink.prune_events_before("resource_usage", cutoff)
                assert 0 < removed <= 1000
                assert removed + sink.prune_events_before("resource_usage", cutoff) == 1002
                assert runner.run(conn.fetchval("SELECT count(*) FROM fabric_events")) == 4
                values = runner.run(conn.fetch("SELECT payload->>'occurred_at' AS stamp FROM fabric_events WHERE entity_type='resource_usage'"))
                assert {v["stamp"] for v in values} == {None, "January 1, 2020", "2020-12-31T23:30:00"}
                assert runner.run(conn.fetchval(
                    "SELECT count(*) FROM fabric_events WHERE payload->>'occurred_at'='January 1, 2020'"
                )) == 1
                assert (
                    runner.run(
                        conn.fetchval(
                            "SELECT count(*) FROM fabric_events WHERE entity_type='mission'"
                        )
                    )
                    == 1
                )
                runner.run(conn.execute("""
                    INSERT INTO fabric_events(entity_type, source_timestamp, payload, event_id)
                    SELECT 'resource_usage', '2022-01-01', '{}', 'new-' || n FROM generate_series(1,1001) n
                """))
                assert sink.prune_events_before("resource_usage", cutoff) == 0
                sink = DurableEventSink(dsn=dsn, run=runner.run)  # restart between pages
                runner.run(conn.execute("""
                    INSERT INTO fabric_events(entity_type, source_timestamp, payload, event_id)
                    SELECT 'resource_usage', '2025-01-01', '{}', 'zz-' || n FROM generate_series(1,1200) n
                """))
                assert sink.prune_events_before("resource_usage", cutoff) == 0
                sink = DurableEventSink(dsn=dsn, run=runner.run)  # restart between pages
                assert sink.prune_events_before("resource_usage", dt.datetime(2023, 1, 1, tzinfo=dt.UTC)) > 0
                runner.run(conn.execute("TRUNCATE fabric_events, resource_retention_cursor"))
                runner.run(conn.execute("""INSERT INTO fabric_events(entity_type, source_timestamp, payload, event_id)
                    SELECT 'resource_usage', now(), '{}', 'kept-' || n FROM generate_series(1,1000) n"""))
                runner.run(conn.execute("""INSERT INTO fabric_events(entity_type,source_timestamp,payload,event_id)
                    VALUES('resource_usage','2019-01-01','{}','z-last')"""))
                sink = DurableEventSink(dsn=dsn, run=runner.run)
                assert sink.prune_events_before("resource_usage", cutoff) == 0
                sink = DurableEventSink(dsn=dsn, run=runner.run)
                assert sink.prune_events_before("resource_usage", cutoff) == 1
                runner.run(conn.execute("ALTER TABLE fabric_events ADD COLUMN entity_id text"))
                runner.run(conn.execute(migration.with_name("0046_projection_checkpoints.sql").read_text()))
                runner.run(conn.execute("""INSERT INTO fabric_events
                    (entity_type,source_timestamp,payload,event_id,schema_version,source_sequence)
                    VALUES('resource_usage','2019-01-01','{"kind":"cpu","value":123,"_envelope":{"content_sha256":"saved","extra":"remove"}}','admission',2,42)"""))
                sink.prune_events_before("resource_usage", cutoff)
                identity = runner.run(conn.fetchrow(
                    "SELECT source_sequence, payload::text FROM fabric_events WHERE event_id='admission'"))
                assert identity and identity[0] == 42
                ledger = SourceLedger()
                row = {"event_id": "admission", "source": "cpu", "source_sequence": 42,
                       "ingest_timestamp": "2019-01-01T00:00:00Z"}
                ledger.replay_tail([{**row, "payload": {"_envelope": {"content_sha256": "saved"}}}])
                ledger.replay_tail([{**row, "payload": identity[1]}])
                with pytest.raises(EnvelopeConflict):
                    ledger.replay_tail([{**row, "payload": {"_envelope": {"content_sha256": "changed"}}}])
                assert json.loads(identity[1]) == {"_envelope": {"content_sha256": "saved"}}
                for _ in range(2):
                    sink.prune_events_before("resource_usage", cutoff)
                changes = runner.run(conn.fetch("SELECT operation FROM projection_event_changes ORDER BY position"))
                assert [r["operation"] for r in changes] == ["I", "D", "I"]
            finally:
                runner.run(conn.close())


def test_replay_uses_envelope_age_for_naive_and_malformed_resource_dates():
    from herdr_engineering.control_plane.retention import sweep_history

    clock = [dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp()]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    for event_id, stamp in enumerate(("2025-12-31T00:00:00", "invalid")):
        repo.record_event("resource_usage", str(event_id), "resource_usage.recorded",
                          {"kind": "cpu", "value": 1, "occurred_at": stamp})
    clock[0] += 31 * 86400
    repo._rebuild_delivery_from_events()
    assert repo.usage_analytics()["resources"]["cpu"]["count"] == 2
    sweep_history(repo)
    assert not repo._events
    assert not repo.usage_analytics()["resources"]


def test_resource_replay_preserves_existing_token_timestamp_policy():
    clock = [dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp()]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    repo.record_event("token_usage", "req", "token_usage.recorded",
                      {"request_id": "req", "occurred_at": "invalid"})
    clock[0] += 31 * 86400
    repo._rebuild_delivery_from_events()
    assert repo._token_usage["req"]["occurred_at"] == repo._stamp()


def test_history_retention_is_a_restart_required_setting():
    from herdr_engineering.cli import RESTART_REQUIRED_KEYS

    assert "history_retention_enabled" in RESTART_REQUIRED_KEYS
