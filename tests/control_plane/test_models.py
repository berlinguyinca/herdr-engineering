"""Store contracts over real migrations and disposable PostgreSQL."""

import pytest

from herdr_engineering.control_plane import models
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def test_retired_store_and_binding_parameters_are_unavailable(database):
    _, conn, _ = database
    assert not hasattr(models, "MissionStore")
    with pytest.raises(TypeError):
        models.SessionStore(conn).create(mission_id="retired")
    with pytest.raises(TypeError):
        models.ServiceStore(conn).register(
            service_name="web", host_id="host", port=8080, mission_id="retired"
        )
    with pytest.raises(TypeError):
        models.ServiceStore(conn).list(mission_id="retired")


def test_session_touch_and_service_lifecycle(database):
    _, conn, run = database
    run(conn.execute("INSERT INTO hosts(host_id) VALUES ($1)", "host_h"))
    sessions = models.SessionStore(conn)
    sid = run(sessions.create(title="Build", agent_role="implementer", host_id="host_h"))
    assert sid.startswith("session_")
    assert run(sessions.get(sid))["last_activity"] is None
    run(sessions.touch(sid))
    [active] = run(sessions.list(status="active"))
    assert active["session_id"] == sid and active["last_activity"] is not None
    assert active["title"] == "Build"
    assert not run(sessions.list(status="stopped"))
    svc = models.ServiceStore(conn)
    service = run(svc.register(service_name="web", host_id="host_h", port=8080, session_id=sid))
    assert service.startswith("service_")
    run(svc.update_health(service, "healthy"))
    assert run(svc.get(service))["health"] == "healthy"
    run(svc.mark_stopped(service))
    assert run(svc.get(service))["status"] == "stopped"
    [record] = run(svc.list(host_id="host_h", session_id=sid))
    assert record["stopped_at"] and record["session_id"] == sid
    assert not run(svc.list(host_id="other"))
    assert not run(svc.list(session_id="unknown"))
    assert len(run(svc.list())) == 1


def test_old_storage_columns_are_not_visible_to_callers(database):
    _, conn, run = database
    sessions = models.SessionStore(conn)
    svc = models.ServiceStore(conn)
    run(conn.execute("INSERT INTO hosts(host_id) VALUES ($1)", "host_h"))
    sid = run(sessions.create())
    key = run(svc.register(service_name="web", host_id="host_h", port=8080, session_id=sid))
    for row in [run(sessions.get(sid)), *run(sessions.list()), run(svc.get(key)), *run(svc.list())]:
        assert "mission_id" not in row
