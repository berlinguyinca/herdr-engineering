"""Retired parents cannot return through session writes, structured storage or journal replay."""

import json

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def test_no_retired_write_surface_or_synthetic_binding():
    repo = ControlPlaneRepo()
    for method in (
        "create_mission",
        "get_mission",
        "list_missions",
        "upsert_mission",
        "set_mission_stage",
        "stage_analytics",
        "mission_timeline",
    ):
        assert not hasattr(repo, method)
    with pytest.raises(TypeError):
        repo.create_session(mission_id="old")
    with pytest.raises(TypeError):
        repo.upsert_session("s", mission_id="old")
    assert "mission_id" not in repo.get_session(repo.create_session())
    assert "missions" not in repo.export_state()


def test_retired_rows_preserved_but_not_materialized(database):
    sink, conn, run = database
    run(conn.execute("INSERT INTO missions(mission_id,title) VALUES ('old','hidden')"))
    run(conn.execute("INSERT INTO sessions(session_id,mission_id,title) VALUES ('s','old','keep')"))
    repo = ControlPlaneRepo(sink=sink)
    repo.record_event(
        "session",
        "s",
        "SessionUpdated",
        {
            "mission_id": "old",
            "mission_key": "pi:old",
            "mission_source": "pi",
            "status": "active",
            "workspace_id": "w",
        },
        require_durable=True,
    )
    recovered = ControlPlaneRepo()
    totals = load_into(recovered, PostgresSource(conn, run=run, use_checkpoints=False))
    assert "missions" not in totals
    assert "mission" not in json.dumps(recovered.get_session("s"))
    assert recovered.get_session("s")["workspace_id"] == "w"
    assert run(conn.fetchval("SELECT mission_id FROM sessions WHERE session_id='s'")) == "old"
