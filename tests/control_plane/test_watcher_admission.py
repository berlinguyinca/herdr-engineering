"""Atomic watcher admission on an isolated PostgreSQL database."""

import asyncio
import time
from dataclasses import replace

import asyncpg
import pytest

from herdr_engineering.control_plane import policy_classes as pc
from herdr_engineering.control_plane.watcher_admission import Action, Envelope, WatcherGate
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def target(*, limit=3, price=1):
    start = time.time() - 60
    policy = pc.PolicyClass(
        name="restart-local",
        action_types=("restart_session",),
        scope=pc.Scope(services=("pi-launcher",)),
        ceiling=pc.Ceiling(10),
        window=pc.TimeWindow(3600, start),
        created_by="operator",
        created_at=start,
        state=pc.STATE_ACTIVE,
        project="agar",
    )
    return Envelope(
        "pi-launcher", "agent-one", "agar", Action.RESTART_SESSION, policy, price, limit, 21600
    )


@pytest.mark.parametrize(
    "limit,price,allowed,reason", [(3, 1, 3, "cap_exhausted"), (10, 4, 2, "outside_policy")]
)
def test_parallel_cap_survives_new_clients_and_replays(database, limit, price, allowed, reason):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    rule = approved(database, limit=limit, price=price)

    async def attempt(n):
        client = await asyncpg.connect(
            dsn, server_settings={"default_transaction_isolation": "repeatable read"}
        )
        try:
            return await WatcherGate(client).reserve(rule, f"attempt-{n}")
        finally:
            await client.close()

    async def race():
        return await asyncio.gather(*(attempt(i) for i in range(8)))

    results = run(race())
    assert sum(r.admitted for r in results) == allowed
    assert {r.reason for r in results if not r.admitted} == {reason}
    assert not any(r.admitted for r in run(race()))
    assert run(conn.fetchval("SELECT count(*) FROM watcher_attempt")) == allowed
    assert run(conn.fetchval("SELECT count(*) FROM watcher_escalation")) == int(
        reason == "cap_exhausted"
    )


def test_stop_revokes_existing_authority_and_release_never_restores_it(database):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    attempt = run(gate.reserve(rule, "before"))
    assert attempt.admitted and run(gate.current(attempt.attempt_id, rule))
    assert run(gate.set_stop(True, actor="operator"))["stopped"]
    assert not run(gate.current(attempt.attempt_id, rule))
    assert run(gate.reserve(rule, "during")).reason == "emergency_stop"
    assert not run(gate.set_stop(False, actor="operator", expected_generation=1))["stopped"]
    assert not run(gate.current(attempt.attempt_id, rule))
    assert not run(gate.reserve(rule, "before")).admitted
    assert run(gate.reserve(rule, "after")).admitted
    assert run(conn.fetchval("SELECT count(*) FROM watcher_stop_audit")) == 2


def test_policy_bound_spend_and_repeated_failure_are_not_bypassed(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=10, price=4)
    assert run(gate.reserve(replace(rule, project="other"), "wrong")).reason == "outside_policy"
    assert (
        run(gate.reserve(replace(rule, action=Action.REQUEUE_JOB), "wrong-action")).reason
        == "outside_policy"
    )
    first = run(gate.reserve(rule, "one"))
    second = run(gate.reserve(rule, "two"))
    assert first.admitted and second.admitted
    assert run(gate.reserve(rule, "three")).reason == "outside_policy"
    for row in (first, second):
        run(gate.finish(row.attempt_id, failure_code="launcher_failed"))
    assert run(gate.reserve(rule, "four")).reason == "repeated_failure"
    assert run(conn.fetchval("SELECT count(*) FROM watcher_escalation")) == 1
    with pytest.raises(ValueError):
        run(gate.finish(first.attempt_id, failure_code="other"))


@pytest.mark.parametrize("checkpoints", [False, True])
def test_authenticated_stop_and_owner_only_release(database, checkpoints):
    import hashlib
    import json
    import secrets
    import threading
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from herdr_engineering.control_plane.api import ControlPlaneServer
    from herdr_engineering.control_plane.bridge import PostgresSource, load_into
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(
        dsn=f"postgresql://t@/postgres?host={socket}", use_checkpoints=checkpoints
    )
    repo = ControlPlaneRepo()
    from herdr_engineering.control_plane.projection_history import PostgresHistory

    load_into(repo, source)
    assert isinstance(repo._durable_history, PostgresHistory if checkpoints else PostgresSource)
    owner, operator, viewer, ingest = (secrets.token_hex(32) for _ in range(4))
    owner_id = "key:" + hashlib.sha256(owner.encode()).hexdigest()[:12]
    server = ControlPlaneServer(
        repo,
        api_keys={owner: "operator", operator: "operator", viewer: "viewer", ingest: "ingest"},
        watcher_stop_owner=owner_id,
        port=0,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()

    def call(key, body=None, path="stop"):
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/watchers/{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "X-API-Key": key},
        )
        try:
            with urlopen(request, timeout=4) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    try:
        assert call("invalid")[0] in (401, 403)
        assert call(viewer)[1]["stopped"] is False
        for report in ("weekly", "status"):
            assert call(viewer, path=report)[0] == 403
            assert call(ingest, path=report)[0] == 403
            assert call(operator, path=report)[0] == 200
            assert call(operator, {}, path=report)[0] == 404
        assert call(operator, path="weekly")[1]["classes"] == []
        assert call(operator, path="status")[1]["targets"] == []

        def board(key, section="health"):
            request = Request(
                f"http://127.0.0.1:{server.port}/api/v1/boards", headers={"X-API-Key": key}
            )
            with urlopen(request, timeout=5) as response:
                return json.load(response)[section].get("watchers")

        assert board(viewer)["stopped"] is False
        assert "targets" not in board(viewer)
        assert board(viewer, "budget") is None
        rule = approved(database)
        gate = WatcherGate(conn, notify=server._broadcast)
        stream_url = f"http://127.0.0.1:{server.port}/api/v1/events/stream"
        with urlopen(Request(stream_url, headers={"X-API-Key": operator}), timeout=5) as stream:
            assert b"StreamConnected" in stream.readline()
            stream.readline()
            held = run(gate.reserve(rule, "from-board"))
            assert b"WatcherStatusChanged" in stream.readline()
            stream.readline()
            [target_row] = board(operator)["targets"]
            assert target_row["state"] == "fixing"
            assert target_row["limit"] == 3 and target_row["window_seconds"] == 21600
            assert target_row["attempts_in_window"] == 1
            report = board(operator, "budget")
            assert report["available"] and not report["truncated"]
            [budget] = report["items"]
            assert budget == {
                "agent": rule.agent,
                "target": rule.target,
                "limit": rule.limit,
                "window_seconds": rule.window_seconds,
                "agent_attempts": 1,
                "target_attempts": 1,
            }
            assert "agent-one" not in json.dumps(board(viewer))
            run(gate.finish(held.attempt_id))
            assert b"WatcherStatusChanged" in stream.readline()
            assert board(operator)["targets"][0]["state"] == "settled"
            assert "pi-launcher" not in json.dumps(board(viewer))

        assert call(viewer, {"stopped": True})[0] == 403
        if not checkpoints:
            source._run(source._conn.close())
        assert call(ingest)[0] == 403
        url = f"http://127.0.0.1:{server.port}/api/v1/events/stream"
        with (
            urlopen(Request(url, headers={"X-API-Key": ingest}), timeout=4) as private,
            urlopen(Request(url, headers={"X-API-Key": viewer}), timeout=4) as public,
        ):
            for stream in (private, public):
                assert b"StreamConnected" in stream.readline()
                stream.readline()
            assert call(operator, {"stopped": True})[1]["stopped"] is True
            repo.record_event("session", "public", "SessionStarted", {"status": "running"})
            assert b"WatcherAdmissionChanged" in public.readline()
            assert b"SessionStarted" in private.readline()
        assert call(operator, {"stopped": False, "generation": 1})[0] == 403
        assert call(owner, {"stopped": False, "generation": 0})[0] == 409
        assert call(owner, {"stopped": False, "generation": 1})[1]["generation"] == 2
        assert call(owner, {"stopped": True, "actor": "other"})[0] == 400
        assert not call(viewer)[1]["stopped"]
        assert run(conn.fetchval("SELECT count(*) FROM watcher_stop_audit")) == 2

        # A closed inbox item alone never restarts automation. The configured
        # owner must release the specific pause against the observed generation.
        for index in range(2):
            row = run(gate.reserve(rule, f"broken-{index}"))
            run(gate.finish(row.attempt_id, failure_code="lost"))
        [target_row] = call(operator, path="status")[1]["targets"]
        assert target_row["state"] == "needs_decision"
        key = target_row["decision_id"]
        body = {"decision_id": key, "generation": 2, "confirmed": True}
        assert call(viewer, body, "resume")[0] == 403
        assert call(operator, body, "resume")[0] == 403
        assert call(owner, body, "resume")[0] == 409
        assert call(owner, {**body, "confirmed": 1}, "resume")[0] == 400
        assert call(owner, {**body, "target": "other"}, "resume")[0] == 400
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/decisions/{key}/resolve",
            data=json.dumps({"resolution": "approve", "via": "tap"}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": owner},
        )
        with urlopen(request, timeout=5) as response:
            assert response.status == 200
        assert run(gate.reserve(rule, "after-card")).reason == "repeated_failure"
        assert call(operator, {"stopped": True})[0] == 200
        assert call(owner, {**body, "generation": 3}, "resume")[0] == 409
        assert call(owner, {"stopped": False, "generation": 3})[0] == 200
        assert call(owner, body, "resume")[0] == 409
        body["generation"] = 4
        assert call(owner, body, "resume")[0] == 200
        assert call(owner, body, "resume")[0] == 409
        assert run(conn.fetchval("SELECT resolved_by FROM watcher_escalation")) == owner_id
        # The cap is still exhausted, so admission creates a new decision.
        assert run(gate.reserve(rule, "after-card")).reason == "cap_exhausted"
        [fresh] = call(operator, path="status")[1]["targets"]
        assert fresh["decision_id"] != key
        assert call(owner, body, "resume")[0] == 409
    finally:
        server.shutdown()
        thread.join(timeout=5)
        source.close()


def _decide(conn, run, resolution):
    """Resolve the card of the open pause the way the decision API stores it."""
    key = run(
        conn.fetchval(
            """SELECT d.decision_id FROM console_decision d JOIN watcher_escalation e
            ON d.source_ref='watcher:'||e.escalation_id::text WHERE e.resolved_at IS NULL"""
        )
    )
    run(
        conn.execute(
            """INSERT INTO console_resolution
            (tenant_id,decision_id,actor,resolution,via_voice,snapshot,resolved_at)
            SELECT tenant_id,decision_id,'owner',$2,false,snapshot,clock_timestamp()
            FROM console_decision WHERE decision_id=$1""",
            key,
            resolution,
        )
    )
    return key


def test_a_denied_card_never_releases_a_pause(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=5)
    for index in range(2):
        row = run(gate.reserve(rule, f"broken-{index}"))
        run(gate.finish(row.attempt_id, failure_code="lost"))
    key = _decide(conn, run, "deny")
    with pytest.raises(ValueError):
        run(gate.resume(key, owner="owner", generation=0))
    assert run(gate.reserve(rule, "after-denial")).reason == "repeated_failure"


def test_failures_before_a_release_do_not_count_toward_the_next_pause(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=9)

    def fail(name):
        row = run(gate.reserve(rule, name))
        assert row.admitted, row.reason
        run(gate.finish(row.attempt_id, failure_code="lost"))

    fail("one")
    fail("two")
    # The clock may be set back between a failure and the release.
    run(conn.execute("UPDATE watcher_attempt SET finished_at=finished_at+interval '1 day'"))
    run(gate.resume(_decide(conn, run, "approve"), owner="owner", generation=0))
    fail("three")
    fail("four")
    assert run(gate.reserve(rule, "five")).reason == "repeated_failure"


def test_repeat_stops_unfinished_work_and_fails_closed_for_actor_changes(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=5)
    rows = [run(gate.reserve(rule, f"incident-{n}")) for n in range(3)]
    for row in rows[:2]:
        run(gate.finish(row.attempt_id, failure_code="same"))
    assert not run(gate.current(rows[2].attempt_id, rule))
    assert (
        run(gate.reserve(replace(rule, agent="other"), "different-agent")).reason
        == "repeated_failure"
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"limit": 0},
        {"limit": False},
        {"window_seconds": 0},
        {"window_seconds": float("nan")},
        {"estimated_cost": None},
        {"estimated_cost": float("inf")},
        {"action": "restart_session"},
        {"agent": " "},
        {"project": "../project"},
    ],
)
def test_invalid_envelope_is_never_an_unbounded_default(patch):
    with pytest.raises(ValueError):
        replace(target(), **patch)


def test_no_charge_for_replay_and_expired_window_allows_a_new_attempt(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=1)
    first = run(gate.reserve(rule, "same"))
    assert run(gate.reserve(rule, "same")).reason == "duplicate"
    run(
        conn.execute(
            """UPDATE watcher_attempt SET admitted_at=clock_timestamp()-interval '7 hours',
                        expires_at=clock_timestamp()-interval '6 hours' WHERE attempt_id=$1""",
            first.attempt_id,
        )
    )
    assert not run(gate.current(first.attempt_id, rule))
    assert run(gate.reserve(rule, "after-window")).admitted


def test_denied_operation_cannot_escalate_a_full_cap(database):
    _, conn, run = database
    rule = approved(database, limit=1)
    gate = WatcherGate(conn)
    admitted = run(gate.reserve(rule, "valid"))
    assert run(gate.reserve(replace(rule, project="wrong"), "wrong")).reason == "outside_policy"
    assert run(gate.current(admitted.attempt_id, rule))
    assert run(conn.fetchval("SELECT count(*) FROM watcher_escalation")) == 0


def test_an_older_database_snapshot_never_proves_current_permission(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    stop = WatcherGate(conn)
    rule = approved(database)
    row = run(stop.reserve(rule, "snapshot"))

    async def race():
        client = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:
            async with client.transaction(isolation="repeatable_read"):
                gate = WatcherGate(client)
                assert not (await gate.state())["stopped"]
                await stop.set_stop(True, actor="operator")
                assert not await gate.current(row.attempt_id, rule)
        finally:
            await client.close()

    run(race())


def test_recheck_requires_the_same_live_envelope_and_rejects_revocation(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database)
    attempt = run(gate.reserve(rule, "policy-recheck"))
    assert run(gate.current(attempt.attempt_id, rule))
    for state in (pc.STATE_SUSPENDED, pc.STATE_REVOKED):
        policy = pc.transition(rule.policy, state, actor="operator", at=time.time())
        assert not run(gate.current(attempt.attempt_id, replace(rule, policy=policy)))
    assert not run(gate.current(attempt.attempt_id, replace(rule, target="changed")))
    assert not run(gate.current(attempt.attempt_id, replace(rule, limit=1)))


@pytest.mark.parametrize("other", [{"agent": "new-agent"}, {"target": "other-launcher"}])
def test_target_and_agent_limits_are_independent(database, other):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=1, services=("pi-launcher", "other-launcher"))
    assert run(gate.reserve(rule, "first")).admitted
    assert run(gate.reserve(replace(rule, **other), "second")).reason == "cap_exhausted"


def test_each_stop_requires_a_fresh_release(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    first = run(gate.set_stop(True, actor="first"))
    second = run(gate.set_stop(True, actor="second"))
    with pytest.raises(ValueError, match="stale"):
        run(gate.set_stop(False, actor="owner", expected_generation=first["generation"]))
    assert run(gate.state()) == second
    assert second["generation"] == first["generation"] + 1
    assert run(conn.fetchval("SELECT count(*) FROM watcher_stop_audit")) == 2


def test_settlement_order_survives_wall_clock_changes(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database)
    success = run(gate.reserve(rule, "successful"))
    run(gate.finish(success.attempt_id))
    run(conn.execute("UPDATE watcher_attempt SET finished_at=finished_at+interval '1 day'"))
    for operation in ("retry1", "retry2"):
        attempt = run(gate.reserve(rule, operation))
        assert attempt.admitted
        run(gate.finish(attempt.attempt_id, failure_code="timeout"))
    assert run(conn.fetchval("SELECT reason FROM watcher_escalation")) == "repeated_failure"


def test_mutations_cannot_report_success_inside_an_outer_transaction(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    gate = WatcherGate(conn)
    row = run(gate.reserve(approved(database), "before"))

    async def check():
        client = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:
            async with conn.transaction():
                with pytest.raises(RuntimeError):
                    await gate.set_stop(True, actor="operator")
                with pytest.raises(RuntimeError):
                    await gate.finish(row.attempt_id)
                assert not (await WatcherGate(client).state())["stopped"]
                assert await client.fetchval("SELECT finished_at IS NULL FROM watcher_attempt")
        finally:
            await client.close()

    run(check())


def approved(database, *, limit=3, price=1, services=("pi-launcher",)):
    from herdr_engineering.control_plane.class_lifecycle import _operation, load_class

    _, conn, run = database
    policy = {
        "name": "restart-local",
        "action_types": ["restart_session"],
        "scope": {"services": list(services)},
        "window_seconds": 3600,
        "spend_ceiling": 10,
        "currency": "USD",
        "project": "agar",
    }
    run(_operation(conn, "propose", "restart-local", "proposer", policy))
    run(_operation(conn, "approve", "restart-local", "owner", {"version": 1, "confirmed": True}))
    return replace(target(limit=limit, price=price), policy=run(load_class(conn, "restart-local")))
