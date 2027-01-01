"""The stop_reader key role and the launcher evidence behind STOP coverage, on real Postgres and HTTP."""

import urllib.error
import urllib.request

import pytest

from herdr_engineering.control_plane.launch_stop import LAUNCHERS
from herdr_engineering.stop_gate import StopGate
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_stop_blocks_claims import (
    OPERATOR,
    OWNER,
    STOP_ROUTE,
    VIEWER,
    call,
    cli,
    control_plane,
)
from tests.stop_plane import write_host

database = private_database
READER = "stop-reader-key"


@pytest.fixture
def server(database):
    with control_plane(database, extra_keys={READER: "stop_reader"}) as running:
        yield running


def test_active_batch_cannot_lose_its_gate(server, tmp_path):
    write_host(tmp_path, f"http://127.0.0.1:{server.port}")
    gate = StopGate("supervisor-dispatch", tmp_path)
    assert gate.refusal() is None
    (tmp_path / ".config/herdr-engineering/stop-gate.json").unlink()
    assert gate.refusal()
    assert StopGate("supervisor-dispatch", tmp_path).refusal() is None


def test_release_does_not_restart_an_old_batch(server, tmp_path):
    write_host(tmp_path, f"http://127.0.0.1:{server.port}")
    gate = StopGate("supervisor-dispatch", tmp_path)
    assert gate.refusal() is None
    status, state = call(server, STOP_ROUTE, {"stopped": True})
    assert status == 200
    assert call(server, STOP_ROUTE, {"stopped": False, "generation": state["generation"]}, key=OWNER)[0] == 200
    assert "was used since" in gate.refusal()
    assert StopGate("supervisor-dispatch", tmp_path).refusal() is None


def status_of(server, method, path, headers, body=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.port}{path}", data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def test_the_reader_sees_the_stop_state_and_nothing_else_in_it(server):
    status, body = call(server, STOP_ROUTE, key=READER)
    assert (status, body) == (200, {"stopped": False, "generation": 0})


@pytest.mark.parametrize("path", [
    "/api/v1/sessions", "/api/v1/decisions", "/api/v1/events", "/api/v1/watchers/status",
    "/api/v1/watchers/weekly", "/api/v1/health", "/api/v1/health?probe=1", "/api/v1/fleet/config",
    "/api/v1/collab/config", "/api/deployments", "/", STOP_ROUTE + "?x=1", STOP_ROUTE + "/",
    "/api/v1/%77atchers/stop",
])
def test_the_reader_can_read_nothing_else(server, path):
    assert status_of(server, "GET", path, {"X-API-Key": READER}) == 403


@pytest.mark.parametrize("method,path", [
    ("POST", STOP_ROUTE), ("POST", "/api/v1/watchers/resume"), ("POST", "/api/v1/ingest"),
    ("POST", "/api/v1/scheduler/reservations/claim"), ("PUT", STOP_ROUTE),
    ("PATCH", STOP_ROUTE), ("DELETE", STOP_ROUTE),
])
def test_the_reader_can_change_nothing(server, method, path):
    headers = {"X-API-Key": READER, "Content-Type": "application/json"}
    assert status_of(server, method, path, headers, b'{"stopped": true}') == 403
    assert call(server, STOP_ROUTE, key=VIEWER)[1]["stopped"] is False


def test_status_covers_a_launcher_only_once_it_has_checked(server, database, tmp_path):
    _, before = call(server, STOP_ROUTE, key=VIEWER)
    assert {row["launcher"] for row in before["launchers"]} == set(LAUNCHERS)
    assert not any(row["covered"] for row in before["launchers"])
    for label in LAUNCHERS.values():
        assert any(entry.startswith(label) for entry in before["not_covered"])
    for name in ("autospec", "AGAR", "gateway", "by hand"):
        assert any(name in entry for entry in before["not_covered"])

    write_host(tmp_path, f"http://127.0.0.1:{server.port}")
    assert StopGate("handoff-controller", tmp_path).refusal() is None
    assert call(server, STOP_ROUTE, {"stopped": True})[0] == 200
    assert "engaged" in StopGate("pi-rollout", tmp_path).refusal()

    _, after = call(server, STOP_ROUTE, key=VIEWER)
    rows = {row["launcher"]: row for row in after["launchers"]}
    [controller] = rows["handoff-controller"]["hosts"]
    assert controller["host"] == "test-host" and controller["generation"] == 0
    assert controller["checked_at"]
    assert rows["pi-rollout"]["covered"] and rows["pi-rollout"]["hosts"][0]["generation"] == 1
    assert not rows["collab-spawn"]["covered"]
    covered = "\n".join(after["covered"])
    assert LAUNCHERS["handoff-controller"] in covered and "test-host" in covered
    assert LAUNCHERS["collab-spawn"] not in covered

    shown = cli(server, tmp_path, "status", key=VIEWER)
    assert shown.returncode == 0, shown.stderr
    assert "test-host" in shown.stdout and LAUNCHERS["collab-spawn"] in shown.stdout

    _, conn, run = database
    run(conn.execute("UPDATE watcher_stop_check SET checked_at = now() - interval '8 days'"))
    _, stale = call(server, STOP_ROUTE, key=VIEWER)
    assert not any(row["covered"] for row in stale["launchers"])


def test_only_a_reader_or_operator_leaves_evidence_and_only_for_known_launchers(server):
    def read(key, launcher, host="h1"):
        headers = {"X-API-Key": key, "X-Herdr-Launcher": launcher, "X-Herdr-Host": host}
        assert status_of(server, "GET", STOP_ROUTE, headers) == 200

    read(VIEWER, "pi-rollout")
    read(READER, "made-up")
    read(READER, "pi-rollout", "bad host")
    _, body = call(server, STOP_ROUTE, key=VIEWER)
    assert not any(row["hosts"] for row in body["launchers"])
    read(OPERATOR, "pi-rollout")
    _, body = call(server, STOP_ROUTE, key=VIEWER)
    assert [row["launcher"] for row in body["launchers"] if row["covered"]] == ["pi-rollout"]


def test_a_released_answer_survives_a_missing_evidence_table(server, database, tmp_path):
    _, conn, run = database
    run(conn.execute("DROP TABLE watcher_stop_check"))
    write_host(tmp_path, f"http://127.0.0.1:{server.port}")
    assert StopGate("pi-rollout", tmp_path).refusal() is None
    status, body = call(server, STOP_ROUTE, key=VIEWER)
    assert status == 200 and not any(row["covered"] for row in body["launchers"])
