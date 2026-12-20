import datetime as dt

from herdr_engineering.control_plane.api import ControlPlaneServer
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
