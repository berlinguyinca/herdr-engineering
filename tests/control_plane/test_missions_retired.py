"""Missions are retired: no write, no storage, and old rows never come back into state.

Real Postgres and a real HTTP server, no mocks.
"""

import json
import threading

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.envelope import EnvelopeConflict
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_api import Client
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_projection_checkpoint_e2e import DSN, durable  # noqa: F401
from tests.control_plane.test_projection_incremental_recovery import (
    FULL,
    assert_equivalent,
    put,
)

database = private_database

PRINCIPAL = {"kind": "agent", "id": "key:pi", "authenticated_by": "api_key"}
RETIRED = {"mission_id": "old-mission", "mission_key": "pi:old-mission", "mission_source": "old-source",
           "instance_id": "old-instance"}


def envelope(entity_type, sequence=0, **extra):
    return {"schema_version": 2, "event_id": f"e-{sequence}", "source": "pi", "source_sequence": sequence,
            "entity_type": entity_type, "entity_id": "s1", "event_type": f"{entity_type}.started",
            "occurred_at": "2026-11-12T10:00:00Z", "payload": {}, **extra}


def assert_no_retired_values(text):
    for value in RETIRED.values():
        assert value not in text


@pytest.mark.parametrize("body", [
    {"entity_type": "mission", "entity_id": "m1", "event_type": "mission.started", "payload": {"title": "T"}},
    envelope("mission", payload={"title": "T"}),
], ids=["v1", "v2"])
def test_a_mission_event_is_refused_before_anything_is_stored(database, body):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    with pytest.raises(ValueError, match="entity type is not accepted"):
        IngestService(repo).ingest(body, PRINCIPAL)
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events")) == 0
    assert repo.export_state()["events"] == {}
    assert repo.ledger.export_checkpoint()["events"] == []


@pytest.mark.parametrize("body", [
    {"entity_type": "mission", "entity_id": "m1", "event_type": "mission.started"},
    envelope("mission"),
], ids=["v1", "v2"])
def test_a_mission_event_over_http_is_a_400(body):
    repo = ControlPlaneRepo()
    server = ControlPlaneServer(repo)
    threading.Thread(target=server.serve, daemon=True).start()
    server.wait_until_ready()
    try:
        status, response = Client(server.port).post("/api/v1/ingest", body)
    finally:
        server.shutdown()
    assert status == 400 and b"entity type is not accepted" in response
    assert repo.export_state()["events"] == {}


def test_a_v1_pi_session_is_recorded_without_the_retired_fields(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    IngestService(repo).ingest({"entity_type": "session", "entity_id": "s1", "event_type": "session.started",
                                "source": "pi", "payload": {**RETIRED, "model": "m", "cwd": "/w"}})
    session = repo.get_session("s1")
    assert session["model"] == "m" and session["cwd"] == "/w"
    assert not RETIRED.keys() & session.keys()
    rows = [dict(r) for r in run(conn.fetch("SELECT * FROM fabric_events"))]
    assert rows and all(r["mission_id"] is None for r in rows)
    assert_no_retired_values(json.dumps(rows, default=str) + json.dumps(repo.export_state()))


def test_a_v2_pi_session_drops_the_retired_fields_and_keeps_duplicate_detection(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    service = IngestService(repo)
    body = envelope("session", mission_id="old-mission", payload={**RETIRED, "model": "m"})
    assert service.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is False
    assert repo.get_session("s1")["model"] == "m"
    rows = [dict(r) for r in run(conn.fetch("SELECT * FROM fabric_events"))]
    assert rows and all(r["mission_id"] is None for r in rows)
    assert_no_retired_values(json.dumps(rows, default=str) + json.dumps(repo.export_state()))

    assert service.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is True
    # A fresh process has only the durable receipt, whose digest still covers what the sender sent.
    restarted = IngestService(ControlPlaneRepo(sink=sink))
    assert restarted.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is True
    changed = {**body, "payload": {**body["payload"], "mission_id": "other"}}
    with pytest.raises(EnvelopeConflict):
        IngestService(ControlPlaneRepo(sink=sink)).ingest(changed, PRINCIPAL)


def test_other_unknown_session_fields_are_still_accepted():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest({"entity_type": "session", "entity_id": "s1", "event_type": "session.started",
                                "payload": {"port": 1, "agent_instance_id": "a", "something_new": True}})
    assert repo.get_session("s1")["status"] == "active"


def test_the_repository_has_no_mission_write_surface():
    repo = ControlPlaneRepo()
    for method in ("create_mission", "get_mission", "list_missions", "upsert_mission",
                   "set_mission_stage", "stage_analytics", "mission_timeline"):
        assert not hasattr(repo, method)
    with pytest.raises(TypeError):
        repo.upsert_session("s", mission_id="old")
    assert "mission_id" not in repo.get_session(repo.create_session())
    state = repo.export_state()
    assert "missions" not in state and "stage_runs" not in state["delivery"]
    assert "missions" not in repo.health()


OLD_SESSION = {"mission_id": "old-mission", "mission_key": "pi:old-mission", "mission_source": "pi",
               "host_id": "h", "agent_role": "pi", "model": "m", "status": "active", "workspace_id": "w"}


def assert_old_session_restored(repo):
    session = repo.get_session("s1")
    assert session["workspace_id"] == "w" and session["model"] == "m"
    assert not {"mission_id", "mission_key", "mission_source"} & session.keys()
    state = repo.export_state()
    assert "missions" not in state and "stage_runs" not in state["delivery"]


def test_an_old_exported_state_with_missions_is_imported_without_them():
    source = ControlPlaneRepo()
    source.upsert_session("s1", workspace_id="w", model="m")
    state = source.export_state()
    state["sessions"]["s1"].update(mission_id="old-mission", mission_key="pi:old-mission", mission_source="pi")
    before = json.dumps(state["sessions"], sort_keys=True)
    state["missions"] = {"pi:old-mission": {"mission_id": "old-mission", "sessions": ["s1"]}}
    state["delivery"]["stage_runs"] = {"pi:old-mission": [{"stage": "testing", "ended_at": None}]}
    repo = ControlPlaneRepo()
    repo.import_state(state)
    assert_old_session_restored(repo)
    assert json.dumps(state["sessions"], sort_keys=True) == before      # the caller's export is not edited


def test_an_old_journal_with_missions_restores_sessions_and_keeps_the_rows(database):
    sink, conn, run = database
    run(conn.execute("INSERT INTO missions(mission_id,title) VALUES ('old-mission','old')"))
    run(conn.execute("INSERT INTO sessions(session_id,mission_id,model) VALUES ('s1','old-mission','m')"))
    old = ControlPlaneRepo(sink=sink)
    old.record_event("mission", "pi:old-mission", "MissionStarted", {"title": "old", "stage": "active"},
                     require_durable=True)
    old.record_event("mission", "pi:old-mission", "MissionStageChanged", {"from": "active", "to": "testing"},
                     require_durable=True)
    old.record_event("session", "s1", "SessionUpdated", OLD_SESSION, session_id="s1", require_durable=True)
    run(conn.execute("UPDATE fabric_events SET mission_id='old-mission'"))       # as the previous release wrote them
    recovered = ControlPlaneRepo()
    totals = load_into(recovered, PostgresSource(conn, run=run, use_checkpoints=False))
    assert "missions" not in totals
    assert_old_session_restored(recovered)
    assert run(conn.fetchval("SELECT count(*) FROM missions")) == 1
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='mission'")) == 2
    assert run(conn.fetchval("SELECT mission_id FROM sessions")) == "old-mission"


@pytest.mark.skipif(not DSN, reason="dedicated HERDR_PERF_PG_DSN required")
def test_checkpoint_restore_over_old_mission_rows_equals_a_full_replay(durable):  # noqa: F811
    conn, run, recover = durable

    async def mission(n, event_type, payload):
        await put(conn, f"mis-{n}", n, "mission", "pi:old-mission", event_type, payload, minute=n)

    async def session(n):
        await put(conn, f"ses-{n}", n, "session", "s1", "SessionUpdated", OLD_SESSION, minute=n)

    run(conn.execute("INSERT INTO missions(mission_id,title) VALUES ('old-mission','old')"))
    run(mission(0, "MissionStarted", {"title": "old", "stage": "active"}))
    run(session(1))
    recover(publish=True)
    # Old rows arriving after the checkpoint: the incremental path must skip them too.
    run(mission(2, "MissionStageChanged", {"from": "active", "to": "testing"}))
    run(session(3))

    incremental, source = assert_equivalent(recover, None)
    assert source.recovery_info["tail_events"] > 0
    assert_old_session_restored(incremental)
    assert_old_session_restored(recover(budgets=FULL)[0])
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='mission'")) == 2
    assert run(conn.fetchval("SELECT count(*) FROM missions")) == 1
