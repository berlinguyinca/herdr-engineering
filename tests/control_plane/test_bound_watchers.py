"""The live policy registry is authoritative, including for queued actions."""

from dataclasses import replace

import pytest

from herdr_engineering.control_plane import class_lifecycle as lifecycle
from herdr_engineering.control_plane.watcher_admission import WatcherGate
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_watcher_admission import target

database = private_database


def test_unregistered_class_cannot_authorize_a_watcher(database):
    _, conn, run = database
    gate = WatcherGate(conn)
    assert not run(gate.reserve(target(), "missing")).admitted
    assert run(conn.fetchval("SELECT count(*) FROM watcher_attempt")) == 0


def test_suspension_invalidates_existing_and_future_admission(database):
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database)
    queued = run(gate.reserve(rule, "queued"))
    assert queued.admitted
    assert run(gate.current(queued.attempt_id, rule))
    run(lifecycle._operation(conn, "suspend", rule.policy.name, "owner", {"version": 2}))
    assert not run(gate.current(queued.attempt_id, rule))
    assert not run(gate.reserve(rule, "stale")).admitted
    assert run(conn.fetchval("SELECT count(*) FROM watcher_attempt")) == 1


def test_repeated_failures_create_one_exception_and_no_routine_cards(database):
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database)
    first = run(gate.reserve(rule, "one"))
    run(gate.finish(first.attempt_id, failure_code="lost"))
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 0
    second = run(gate.reserve(rule, "two"))
    run(gate.finish(second.attempt_id, failure_code="lost"))
    assert run(gate.reserve(rule, "three")).reason == "repeated_failure"
    assert (
        run(conn.fetchval("SELECT count(*) FROM console_decision WHERE NOT routine AND NOT urgent"))
        == 1
    )
    assert run(conn.fetchval("SELECT count(*) FROM watcher_escalation")) == 1


def test_weekly_audit_uses_only_settled_attempts_and_reports_pauses(database):
    from herdr_engineering.control_plane.watcher_reports import watcher_digest, watcher_status
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database)
    held = run(gate.reserve(rule, "pending"))
    assert run(watcher_digest(conn))["classes"] == []
    assert run(watcher_status(conn))["targets"][0]["state"] == "fixing"
    run(gate.finish(held.attempt_id, failure_code="timeout"))
    second = run(gate.reserve(rule, "retry"))
    run(gate.finish(second.attempt_id, failure_code="timeout"))
    report = run(watcher_digest(conn))
    [row] = report["classes"]
    assert row["executions"] == 2 and row["spend"] == 2
    assert report["settlements"] == [{"class": "restart-local", "succeeded": 0, "failed": 2}]
    status = run(watcher_status(conn))
    assert status["targets"][0]["state"] == "needs_decision"
    assert status["targets"][0]["attempts"] == 2
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 1


def _settled(database):
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    held = run(gate.reserve(approved(database), "settled"))
    run(gate.finish(held.attempt_id))
    return conn, run


@pytest.mark.parametrize(
    "path,value,reason",
    [
        ("{class}", '"unregistered"', "missing class history"),
        ("{currency}", '"EUR"', "inconsistent class history"),
    ],
)
def test_weekly_report_is_unavailable_when_history_cannot_be_trusted(database, path, value, reason):
    from herdr_engineering.control_plane.watcher_reports import watcher_digest

    conn, run = _settled(database)
    run(
        conn.execute(
            "UPDATE watcher_attempt SET audit=jsonb_set(audit,$1::text::text[],$2::text::jsonb)",
            path,
            value,
        )
    )
    assert run(watcher_digest(conn)) == {"available": False, "reason": reason}


def test_weekly_report_refuses_to_drop_rows_beyond_its_limit(database):
    from herdr_engineering.control_plane.policy_classes import MAX_DIGEST_ROWS
    from herdr_engineering.control_plane.watcher_reports import watcher_digest

    conn, run = _settled(database)
    run(
        conn.execute(
            """INSERT INTO watcher_attempt(attempt_id,operation_id,generation,target,agent,project,action,
            policy_name,currency,cost,admitted_at,expires_at,audit,envelope_digest,finished_at,settlement_id)
            SELECT gen_random_uuid(),'copy-'||n,generation,target,agent,project,action,policy_name,currency,cost,
            admitted_at,expires_at,audit,envelope_digest,finished_at,settlement_id+n
            FROM watcher_attempt CROSS JOIN generate_series(1,$1::int) n""",
            MAX_DIGEST_ROWS,
        )
    )
    assert run(watcher_digest(conn)) == {
        "available": False,
        "reason": "weekly audit exceeds report limit",
    }


def test_status_separates_every_state_and_keeps_unrecorded_limits_unknown(database):
    from herdr_engineering.control_plane.watcher_reports import watcher_status
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    names = ("done", "broken", "lapsed", "running")
    rule = approved(database, services=names)
    held = {
        name: run(gate.reserve(replace(rule, target=name, agent="agent-" + name), name))
        for name in names
    }
    assert all(row.admitted for row in held.values())
    run(gate.finish(held["done"].attempt_id))
    run(gate.finish(held["broken"].attempt_id, failure_code="timeout"))
    run(
        conn.execute(
            """UPDATE watcher_attempt SET admitted_at=admitted_at-interval '2 days',
            expires_at=admitted_at-interval '1 day',attempt_limit=NULL,window_seconds=NULL
            WHERE target='lapsed'"""
        )
    )

    def targets():
        return {row["target"]: row for row in run(watcher_status(conn))["targets"]}

    rows = targets()
    assert {name: row["state"] for name, row in rows.items()} == {
        "done": "settled",
        "broken": "failed",
        "lapsed": "unknown",
        "running": "fixing",
    }
    assert rows["lapsed"]["limit"] is None and rows["lapsed"]["attempts_in_window"] is None
    assert rows["lapsed"]["attempts"] == 0
    assert rows["running"]["limit"] == 3 and rows["running"]["attempts_in_window"] == 1

    again = run(gate.reserve(replace(rule, target="done", agent="agent-done"), "done-again"))
    assert again.admitted and targets()["done"]["state"] == "fixing"
    run(gate.set_stop(True, actor="operator"))
    assert {name: row["state"] for name, row in targets().items()} == {
        "done": "stopped",
        "broken": "failed",
        "lapsed": "stopped",
        "running": "stopped",
    }


def test_approval_cannot_revive_a_previously_revoked_unfinished_attempt(database):
    from herdr_engineering.control_plane.decision_inbox import Resolution
    from herdr_engineering.control_plane.decision_routes import DecisionService
    from herdr_engineering.control_plane.watcher_reports import watcher_status
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=1)
    first = run(gate.reserve(rule, "held"))
    assert run(gate.reserve(rule, "extra")).reason == "cap_exhausted"
    key = run(watcher_status(conn))["targets"][0]["decision_id"]
    service = DecisionService(None, None)

    async def approve():
        async with conn.transaction():
            await service._change(
                conn,
                key,
                "resolve",
                "operator",
                Resolution.APPROVE,
                {"resolution": "approve", "via": "tap"},
            )

    run(approve())
    with pytest.raises(ValueError, match="unsettled"):
        run(gate.resume(key, owner="owner", generation=0))
    assert not run(gate.current(first.attempt_id, rule))
    run(gate.finish(first.attempt_id, failure_code="revoked"))
    run(gate.resume(key, owner="owner", generation=0))
    assert not run(gate.current(first.attempt_id, rule))
    assert run(gate.reserve(rule, "extra")).reason == "cap_exhausted"


def test_agent_budget_spans_targets_and_each_window_uses_its_own_duration(database):
    from dataclasses import replace

    from herdr_engineering.control_plane.watcher_reports import watcher_status
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    a = approved(database, services=("pi-launcher", "other-launcher"))
    b = replace(a, target="other-launcher", window_seconds=60)
    for i, rule in enumerate([a, b]):
        row = run(gate.reserve(rule, f"run-{i}"))
        run(gate.finish(row.attempt_id))
    run(
        conn.execute(
            "UPDATE watcher_attempt SET admitted_at=admitted_at-interval '5 minutes' WHERE operation_id='run-0'"
        )
    )
    report = run(watcher_status(conn))["run_budgets"]
    entries = {row["target"]: row for row in report["items"]}
    assert entries[a.target]["agent_attempts"] == 2
    assert entries[a.target]["target_attempts"] == 1
    assert entries[b.target]["agent_attempts"] == 1
    run(conn.execute("UPDATE watcher_attempt SET attempt_limit=NULL,window_seconds=NULL"))
    assert all(
        row["agent_attempts"] is None and row["target_attempts"] is None
        for row in run(watcher_status(conn))["run_budgets"]["items"]
    )


def test_agent_budget_reads_the_latest_attempt_of_every_pair_through_the_index(database):
    from herdr_engineering.control_plane.watcher_reports import watcher_status
    from tests.control_plane.test_watcher_admission import approved

    _, conn, run = database
    gate = WatcherGate(conn)
    rule = approved(database, limit=9, services=("one", "two"))
    order = [("a", "one"), ("b", "one"), ("a", "two"), ("a", "one")]
    for n, (agent, name) in enumerate(order):
        held = run(gate.reserve(replace(rule, agent=agent, target=name, limit=5 + n), f"run-{n}"))
        assert held.admitted
        run(gate.finish(held.attempt_id))
    items = run(watcher_status(conn))["run_budgets"]["items"]
    assert [
        (r["agent"], r["target"], r["limit"], r["agent_attempts"], r["target_attempts"])
        for r in items
    ] == [("a", "one", 8, 3, 3), ("a", "two", 7, 3, 1), ("b", "one", 6, 1, 3)]
    run(conn.execute("SET enable_seqscan=off"))
    plan = run(
        conn.fetch(
            """EXPLAIN SELECT agent,target FROM watcher_attempt
            WHERE (agent,target)>('a','one') ORDER BY agent,target LIMIT 1"""
        )
    )
    assert any("watcher_agent_target_time" in row[0] for row in plan)
