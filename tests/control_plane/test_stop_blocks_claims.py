"""Emergency STOP refuses the scheduler execution claim and CI fix dispatch, on real Postgres and HTTP."""

import asyncio
import hashlib
import json
import os
import pickle
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.launch_stop import LaunchStopped, StopStateUnreadable
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane.test_ci_fix import Provider
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database  # a private Postgres with every migration applied

ROOT = Path(__file__).resolve().parents[2]
OWNER, OPERATOR, VIEWER = "stop-owner-key", "stop-operator-key", "stop-viewer-key"
OWNER_ID = "key:" + hashlib.sha256(OWNER.encode()).hexdigest()[:12]
CI_FIX = {
    "enabled": True,
    "hosts": ["bender"],
    "agent_api_key": "stop-agent-key",
    "max_concurrent": {"global": 5, "per_host": 5},
}
CLAIM_ROUTE = "/api/v1/scheduler/reservations/claim"
CI_ROUTE = "/api/v1/ci/fix/claim"
STOP_ROUTE = "/api/v1/watchers/stop"


def _dsn(database):
    _, conn, run = database
    return f"postgresql://t@/postgres?host={run(conn.fetchval('SHOW unix_socket_directories'))}"


@contextmanager
def control_plane(database, *, extra_keys=None, **options):
    dsn = _dsn(database)
    repo = ControlPlaneRepo(sink=DurableEventSink(dsn=dsn))
    load_into(repo, PostgresSource(dsn=dsn))
    server = ControlPlaneServer(
        repo,
        api_keys={OWNER: "operator", OPERATOR: "operator", VIEWER: "viewer", **(extra_keys or {})},
        watcher_stop_owner=OWNER_ID,
        scheduler_admission=True,
        ci_fix=CI_FIX,
        port=0,
        **options,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def call(server, path, body=None, key=OPERATOR):
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def committed_reservation(server):
    repo = server.repo
    repo.upsert_host(
        "test-host",
        "test-host",
        None,
        host_uid="uid-test-host",
        scheduler_owned=True,
        scheduler_trusted=True,
        scheduler_policy={"mode": "automatic", "revision": 1},
        scheduler_capacity={"total_cpu": 10, "total_memory_gib": 100, "total_disk_gib": 100},
    )
    repo.record_telemetry("test-host", {"freshness_seconds": 0})
    row = server.scheduler.reserve(
        {
            "request_id": "stop-launch",
            "agent_family": "codex",
            "resource_profile": {"class": "coding", "cpu_cores": 1},
        },
        "test-owner",
    )
    server.scheduler.commit(row["reservation_id"])
    return row["reservation_id"]


def queued_fix(server):
    view, _ = server.ci_fix.request(SimpleNamespace(_factory=Provider), "17", 12, "stop-op")
    return view["id"]


def claim_scheduler(server, reservation):
    status, body = call(server, CLAIM_ROUTE, {"reservation_id": reservation})
    return status == 200 and body.get("execution_claimed") is True, body


def claim_ci(server, _fix):
    status, body = call(server, CI_ROUTE, {"host": "bender"})
    assert status == 200, body
    return body["request"] is not None, body


CLAIMS = {"scheduler": (committed_reservation, claim_scheduler), "ci_fix": (queued_fix, claim_ci)}
DURABLE_CLAIMS = {
    "scheduler": "SELECT count(*) FROM fabric_events WHERE entity_type='scheduler_reservation' "
    "AND payload->>'execution_claimed'='true'",
    "ci_fix": "SELECT count(*) FROM fabric_events WHERE entity_type='ci_fix' AND payload->>'state'='claimed'",
}


def durable_claims(database, kind):
    _, conn, run = database
    return run(conn.fetchval(DURABLE_CLAIMS[kind]))


def nothing_claimed(server, database):
    assert durable_claims(database, "scheduler") == 0
    assert durable_claims(database, "ci_fix") == 0
    assert not any(
        row.get("execution_claimed") for row in server.repo.list_scheduler_reservations()
    )
    assert server.ci_fix.list(active=True)["fixes"] == [] or all(
        row["state"] == "queued" for row in server.ci_fix.list()["fixes"]
    )


def stop_items(database):
    _, conn, run = database
    return run(
        conn.fetch(
            "SELECT urgent,routine,snapshot FROM console_decision WHERE source_ref LIKE 'emergency_stop:%'"
        )
    )


def test_stop_refuses_both_claims_makes_one_urgent_item_and_release_restores(database):
    with control_plane(database) as server:
        reservation, fix = committed_reservation(server), queued_fix(server)
        assert call(server, STOP_ROUTE, {"stopped": True})[1]["stopped"] is True

        claimed, body = claim_scheduler(server, reservation)
        assert not claimed and "Emergency STOP is engaged" in body["error"]
        claimed, body = claim_ci(server, fix)
        assert not claimed and "Emergency STOP is engaged" in body["reason"]
        nothing_claimed(server, database)

        # Repeating the call, by another operator too, is the same engagement.
        assert call(server, STOP_ROUTE, {"stopped": True})[0] == 200
        status, repeated = call(server, STOP_ROUTE, {"stopped": True}, key=OWNER)
        assert status == 200
        [item] = stop_items(database)
        assert item["urgent"] is True and item["routine"] is False
        snapshot = json.loads(item["snapshot"])
        assert snapshot["escalation_reason"] == "emergency_stop"
        pending = call(server, "/api/v1/decisions")[1]["items"]
        assert [row["escalation_reason"] for row in pending] == ["emergency_stop"]

        release = {"stopped": False, "generation": repeated["generation"]}
        assert call(server, STOP_ROUTE, release)[0] == 403
        assert call(server, STOP_ROUTE, release, key=OWNER)[0] == 200
        assert claim_scheduler(server, reservation)[0]
        assert claim_ci(server, fix)[0]
        assert durable_claims(database, "scheduler") == 1
        assert durable_claims(database, "ci_fix") == 1
        assert server.ci_fix.get(fix)["state"] == "claimed"

        assert call(server, STOP_ROUTE, {"stopped": True})[0] == 200
        assert len(stop_items(database)) == 2  # a new engagement is a new item


def test_stop_status_names_what_is_and_is_not_covered(database):
    with control_plane(database) as server:
        status, body = call(server, STOP_ROUTE, key=VIEWER)
        assert status == 200
        assert any("scheduler" in entry for entry in body["covered"])
        assert any("CI fix" in entry for entry in body["covered"])
        assert any("supervisor" in entry for entry in body["not_covered"])
        assert any("by hand" in entry for entry in body["not_covered"])


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM watcher_control",
        "ALTER TABLE watcher_control RENAME TO watcher_control_gone",
    ],
)
def test_an_unreadable_stop_state_refuses_both_claims(database, damage):
    _, conn, run = database
    with control_plane(database) as server:
        reservation, fix = committed_reservation(server), queued_fix(server)
        run(conn.execute(damage))
        claimed, body = claim_scheduler(server, reservation)
        assert not claimed and "cannot be read" in body["error"]
        claimed, body = claim_ci(server, fix)
        assert not claimed and "cannot be read" in body["reason"]
        nothing_claimed(server, database)


def test_a_switch_the_event_sink_cannot_check_refuses_both_claims(database, acknowledged_sink):
    with control_plane(database) as server:
        reservation, fix = committed_reservation(server), queued_fix(server)
        server.repo._sink = acknowledged_sink  # storage can hold STOP, the sink cannot read it
        claimed, body = claim_scheduler(server, reservation)
        assert not claimed and "cannot be read" in body["error"]
        claimed, body = claim_ci(server, fix)
        assert not claimed and "cannot be read" in body["reason"]


PAUSE_KEY = 811_001


def _pause_claim_inserts(database, kind):
    """A real trigger that holds the claim's own transaction open after its STOP check."""
    _, conn, run = database
    condition = {
        "scheduler": "NEW.entity_type='scheduler_reservation' AND NEW.payload->>'execution_claimed'='true'",
        "ci_fix": "NEW.entity_type='ci_fix' AND NEW.payload->>'state'='claimed'",
    }[kind]
    run(
        conn.execute(f"""
        CREATE FUNCTION pause_claim() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN PERFORM pg_advisory_xact_lock({PAUSE_KEY}); RETURN NEW; END $$;
        CREATE TRIGGER pause_claim BEFORE INSERT ON fabric_events
        FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION pause_claim();
        SELECT pg_advisory_lock({PAUSE_KEY});
    """)
    )


def _wait_for_blocked(database, count):
    _, conn, run = database
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if run(conn.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted")) >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f"expected {count} blocked lock requests")


def _background(target):
    box = {}
    thread = threading.Thread(target=lambda: box.update(result=target()), daemon=True)
    thread.start()
    return thread, box


@pytest.mark.parametrize("kind", sorted(CLAIMS))
def test_engaging_waits_for_a_claim_that_is_already_committing(database, kind):
    _, conn, run = database
    prepare, claim = CLAIMS[kind]
    with control_plane(database) as server:
        target = prepare(server)
        _pause_claim_inserts(database, kind)
        claiming, claimed = _background(lambda: claim(server, target))
        _wait_for_blocked(database, 1)
        stopping, stopped = _background(lambda: call(server, STOP_ROUTE, {"stopped": True}))
        _wait_for_blocked(database, 2)
        assert stopping.is_alive()  # STOP cannot be reported while a claim may still commit
        run(conn.execute(f"SELECT pg_advisory_unlock({PAUSE_KEY})"))
        claiming.join(timeout=10)
        stopping.join(timeout=10)
        assert claimed["result"][0] is True
        assert stopped["result"][0] == 200 and stopped["result"][1]["stopped"] is True


@pytest.mark.parametrize("kind", sorted(CLAIMS))
def test_a_claim_waits_for_an_uncommitted_stop_and_is_refused(database, kind):
    dsn = _dsn(database)
    prepare, claim = CLAIMS[kind]
    with control_plane(database) as server, asyncio.Runner() as runner:
        target = prepare(server)
        other = runner.run(asyncpg.connect(dsn))
        try:
            engaging = other.transaction()
            runner.run(engaging.start())
            runner.run(
                other.execute("UPDATE watcher_control SET stopped=true,generation=generation+1")
            )
            claiming, claimed = _background(lambda: claim(server, target))
            _wait_for_blocked(database, 1)
            assert claiming.is_alive()
            runner.run(engaging.commit())
            claiming.join(timeout=10)
        finally:
            runner.run(other.close())
        assert claimed["result"][0] is False
        assert "Emergency STOP is engaged" in json.dumps(claimed["result"][1])
        assert durable_claims(database, kind) == 0


def cli(server, tmp_path, *argv, key=OPERATOR):
    key_file = tmp_path / "key"
    key_file.write_text(key)
    key_file.chmod(0o600)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "herdr_engineering.cli",
            "console",
            *argv,
            "--control-plane",
            f"http://127.0.0.1:{server.port}",
            "--api-key-file",
            str(key_file),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def test_cli_stop_status_and_owner_release(database, tmp_path):
    with control_plane(database) as server:
        before = cli(server, tmp_path, "status", key=VIEWER)
        assert before.returncode == 0, before.stderr
        assert "Emergency STOP: released" in before.stdout
        assert "NOT covered" in before.stdout and "supervisor" in before.stdout

        refused = cli(server, tmp_path, "stop", key=VIEWER)
        assert refused.returncode == 1 and "operator" in refused.stderr

        engaged = cli(server, tmp_path, "stop")
        assert engaged.returncode == 0, engaged.stderr
        assert "Emergency STOP: ENGAGED (generation 1)" in engaged.stdout
        assert "NOT covered" in engaged.stdout and "not recalled" in engaged.stdout
        assert len(stop_items(database)) == 1

        not_owner = cli(server, tmp_path, "release", "--generation", "1")
        assert not_owner.returncode == 1
        assert cli(server, tmp_path, "release", "--generation", "9", key=OWNER).returncode == 1
        missing = cli(server, tmp_path, "release", key=OWNER)
        assert missing.returncode == 2 and "--generation" in missing.stderr
        released = cli(server, tmp_path, "release", "--generation", "1", key=OWNER)
        assert released.returncode == 0, released.stderr
        assert "Emergency STOP: released (generation 2)" in released.stdout


def test_cli_reports_an_unreachable_control_plane_as_unknown(tmp_path):
    class Nowhere:
        port = 1

    result = cli(Nowhere(), tmp_path, "status")
    assert result.returncode == 1
    assert "unknown" in result.stderr


@pytest.mark.parametrize("error", [LaunchStopped(), StopStateUnreadable()])
def test_a_refusal_crosses_a_process_boundary(error):
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error) and str(copy) == str(error)


def _break_the_inbox(database, statement="RAISE EXCEPTION 'inbox unavailable'"):
    """A real trigger that makes every decision inbox insert fail."""
    _, conn, run = database
    run(
        conn.execute(f"""
        CREATE FUNCTION break_inbox() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN {statement}; RETURN NEW; END $$;
        CREATE TRIGGER break_inbox BEFORE INSERT ON console_decision
        FOR EACH ROW EXECUTE FUNCTION break_inbox();
    """)
    )


def test_stop_engages_without_its_inbox_item_and_a_repeat_makes_it_once(database, tmp_path):
    _, conn, run = database
    with control_plane(database) as server:
        reservation, fix = committed_reservation(server), queued_fix(server)
        _break_the_inbox(database)
        engaged = cli(server, tmp_path, "stop")
        assert engaged.returncode == 0, engaged.stderr
        assert "Emergency STOP: ENGAGED" in engaged.stdout
        assert "inbox item could not be made" in engaged.stdout
        status, body = call(server, STOP_ROUTE, {"stopped": True})
        assert status == 200 and body["stopped"] is True and body["announced"] is False
        assert not claim_scheduler(server, reservation)[0]
        assert not claim_ci(server, fix)[0]
        nothing_claimed(server, database)
        assert stop_items(database) == []

        run(conn.execute("DROP TRIGGER break_inbox ON console_decision"))
        for _ in range(2):  # each repeat bumps the generation; the engagement keeps one item
            status, body = call(server, STOP_ROUTE, {"stopped": True})
            assert status == 200 and "announced" not in body
            assert len(stop_items(database)) == 1

        release = {"stopped": False, "generation": body["generation"]}
        assert call(server, STOP_ROUTE, release, key=OWNER)[0] == 200
        assert "announced" not in call(server, STOP_ROUTE, {"stopped": True})[1]
        assert len(stop_items(database)) == 2


def test_a_connection_lost_while_engaging_is_not_reported_as_engaged(database, tmp_path):
    with control_plane(database) as server:
        _break_the_inbox(database, "PERFORM pg_terminate_backend(pg_backend_pid())")
        result = cli(server, tmp_path, "stop")
        assert result.returncode == 1 and "STOP state unknown" in result.stderr
        assert "ENGAGED" not in result.stdout
        status, body = call(server, STOP_ROUTE)
        assert status == 200 and body["stopped"] is False
