"""The issue handoff is single-use, including after restart and uncertain publication."""

import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import asyncpg
import pytest

from herdr_engineering.control_plane.watcher_admission import WatcherGate
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_watcher_admission import approved

database = private_database
OWNER = {"pi-launcher": ("agar", "berlinguyinca/agar")}


def paused(database):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    for n in range(2):
        held = run(gate.reserve(rule, f"restricted-operation-{n}"))
        run(gate.finish(held.attempt_id, failure_code="restricted-diagnostic"))
    return run(conn.fetchval("SELECT escalation_id FROM watcher_escalation"))


def test_concurrent_claims_yield_one_safe_issue_and_restart_never_resends(database):
    from herdr_engineering.control_plane.watcher_issues import claim, linked

    _, conn, run = database
    escalation = paused(database)
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def send():
        client = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:
            return await claim(client, escalation, OWNER)
        finally:
            await client.close()

    async def race():
        return await asyncio.gather(*(send() for _ in range(6)))

    [draft] = [row for row in run(race()) if row]
    assert draft["repo"] == "berlinguyinca/agar"
    assert "same failure" in draft["body"]
    assert draft["body"].count("restart_session") == 2
    for value in ("restricted", "agent-one", "pi-launcher", str(escalation)):
        assert value not in json.dumps(draft)
    assert run(claim(conn, escalation, OWNER)) is None
    with pytest.raises(ValueError):
        run(linked(conn, escalation, "other/project", 34))
    run(linked(conn, escalation, draft["repo"], 34))
    run(linked(conn, escalation, draft["repo"], 34))
    with pytest.raises(ValueError):
        run(linked(conn, escalation, draft["repo"], 35))
    assert run(claim(conn, escalation, OWNER)) is None


def test_unknown_owner_or_closed_escalation_never_authorizes_publication(database):
    from herdr_engineering.control_plane.watcher_issues import claim

    _, conn, run = database
    escalation = paused(database)
    assert run(claim(conn, escalation, {})) is None
    assert run(claim(conn, escalation, {"pi-launcher": ("other", "berlinguyinca/agar")})) is None
    run(conn.execute("UPDATE watcher_escalation SET resolved_at=clock_timestamp()"))
    assert run(claim(conn, escalation, OWNER)) is None


@pytest.mark.parametrize("linked_already", [True, False])
def test_recurring_incident_does_not_duplicate_a_pending_or_open_issue(database, linked_already):
    from herdr_engineering.control_plane import watcher_issues as issues

    _, conn, run = database
    previous = paused(database)
    first = run(issues.claim(conn, previous, OWNER))
    if linked_already:
        run(issues.linked(conn, previous, first["repo"], 84))
    run(conn.execute("UPDATE watcher_escalation SET resolved_at=clock_timestamp()"))
    latest = run(
        conn.fetchval("""
        INSERT INTO watcher_escalation(escalation_id,target,agent,project,reason,failure_code)
        SELECT gen_random_uuid(),target,agent,project,reason,failure_code FROM watcher_escalation
        RETURNING escalation_id
    """)
    )
    assert run(issues.claim(conn, latest, OWNER)) is None
    prior = run(issues.outstanding(conn, latest, OWNER))
    assert prior["marker"] in first["body"]
    assert prior["number"] == (84 if linked_already else None)
    assert run(issues.outstanding(conn, latest, {})) is None
    with pytest.raises(ValueError):
        run(issues.confirm_closed(conn, previous, first["repo"], 85))
    if not linked_already:
        run(issues.linked(conn, previous, first["repo"], 84))
    run(issues.confirm_closed(conn, previous, first["repo"], 84))
    assert run(issues.outstanding(conn, latest, OWNER)) is None
    second = run(issues.claim(conn, latest, OWNER))
    assert second and prior["marker"] not in second["body"]
    assert run(issues.claim(conn, latest, OWNER)) is None


def recur(database, **changed):
    """Release the open pause and record the next one, with the given columns changed."""
    _, conn, run = database
    run(conn.execute("UPDATE watcher_escalation SET resolved_at=clock_timestamp()"))
    row = dict(run(conn.fetchrow("SELECT * FROM watcher_escalation"))) | changed
    return run(
        conn.fetchval(
            """INSERT INTO watcher_escalation(escalation_id,target,agent,project,reason,failure_code)
            VALUES ($1,$2,$3,$4,$5,$6) RETURNING escalation_id""",
            uuid4(),
            *(row[name] for name in ("target", "agent", "project", "reason", "failure_code")),
        )
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"failure_code": "another-diagnostic"},
        {"reason": "cap_exhausted", "failure_code": None},
        {"target": "other-service"},
    ],
)
def test_a_different_incident_is_not_blocked_by_an_open_receipt(database, changed):
    from herdr_engineering.control_plane.watcher_issues import claim, outstanding

    _, conn, run = database
    owners = OWNER | {"other-service": OWNER["pi-launcher"]}
    assert run(claim(conn, paused(database), owners))
    latest = recur(database, **changed)
    assert run(outstanding(conn, latest, owners)) is None
    assert run(claim(conn, latest, owners))


def test_a_repeated_cap_pause_without_a_failure_code_is_blocked(database):
    from herdr_engineering.control_plane.watcher_issues import claim, outstanding

    _, conn, run = database
    draft = draft_after(database, 1, limit=1)
    latest = recur(database)
    assert run(conn.fetchval("SELECT bool_and(failure_code IS NULL) FROM watcher_escalation"))
    assert run(outstanding(conn, latest, OWNER))["marker"] in draft["body"]
    assert run(claim(conn, latest, OWNER)) is None


def test_a_receipt_survives_a_change_of_case_in_the_owner_map(database):
    from herdr_engineering.control_plane import watcher_issues as issues

    _, conn, run = database
    previous = paused(database)
    run(issues.claim(conn, previous, OWNER))
    renamed = {"pi-launcher": ("agar", "BerlinGuyInCA/AGAR")}
    latest = recur(database)
    assert run(issues.outstanding(conn, latest, renamed))["repo"] == "berlinguyinca/agar"
    run(issues.linked(conn, previous, "BerlinGuyInCA/AGAR", 84))
    run(issues.confirm_closed(conn, previous, "BerlinGuyInCA/AGAR", 84))
    assert run(issues.claim(conn, latest, renamed))


def test_confirming_a_closure_is_idempotent_and_validates_its_input(database):
    from herdr_engineering.control_plane import watcher_issues as issues

    _, conn, run = database
    escalation = paused(database)
    repo = run(issues.claim(conn, escalation, OWNER))["repo"]
    with pytest.raises(ValueError, match="no matching issue receipt"):
        run(issues.confirm_closed(conn, escalation, repo, 84))
    run(issues.linked(conn, escalation, repo, 84))
    for number in (0, -1, 2**63, True, "84", None):
        with pytest.raises(ValueError, match="invalid issue number"):
            run(issues.confirm_closed(conn, escalation, repo, number))
    run(conn.execute("BEGIN"))
    try:
        with pytest.raises(RuntimeError, match="must commit independently"):
            run(issues.confirm_closed(conn, escalation, repo, 84))
    finally:
        run(conn.execute("ROLLBACK"))
    closed = "SELECT confirmed_closed_at FROM watcher_issue_receipt"
    assert run(conn.fetchval(closed)) is None
    run(issues.confirm_closed(conn, escalation, repo, 84))
    first = run(conn.fetchval(closed))
    run(issues.confirm_closed(conn, escalation, repo, 84))
    assert first and run(conn.fetchval(closed)) == first


def draft_after(database, attempts, *, limit, settle=()):
    """Reach the attempt cap, then return the one draft of the resulting escalation."""
    from herdr_engineering.control_plane.watcher_issues import claim

    _, conn, run = database
    rule = approved(database, limit=limit)
    gate = WatcherGate(conn)
    held = [run(gate.reserve(rule, f"operation-{n}")) for n in range(attempts)]
    assert all(row.admitted for row in held)
    for row, failure in zip(held, settle, strict=False):
        run(gate.finish(row.attempt_id, failure_code=failure))
    assert run(gate.reserve(rule, "over-the-cap")).reason == "cap_exhausted"
    escalation = run(conn.fetchval("SELECT escalation_id FROM watcher_escalation"))
    return run(claim(conn, escalation, OWNER))


def test_cap_draft_reports_settled_failed_and_unsettled_attempts_newest_first(database):
    body = draft_after(database, 3, limit=3, settle=(None, "restricted-diagnostic"))["body"]
    assert "The rolling attempt limit was reached." in body
    rows = [line for line in body.splitlines() if line.startswith("- ")]
    assert [row.rsplit("  ", 1)[1] for row in rows] == ["unsettled", "failed", "settled"]
    assert "restricted" not in body


def test_draft_lists_at_most_five_attempts(database):
    body = draft_after(database, 6, limit=6)["body"]
    assert body.count("restart_session") == 5


def test_shared_agent_cap_without_an_attempt_on_the_target_says_so(database):
    from herdr_engineering.control_plane.watcher_issues import claim

    _, conn, run = database
    rule = approved(database, limit=1, services=("pi-launcher", "other-service"))
    gate = WatcherGate(conn)
    assert run(gate.reserve(replace(rule, target="other-service"), "elsewhere")).admitted
    assert run(gate.reserve(rule, "over-the-cap")).reason == "cap_exhausted"
    escalation = run(conn.fetchval("SELECT escalation_id FROM watcher_escalation"))
    body = run(claim(conn, escalation, OWNER))["body"]
    assert "No prior attempt on this target. Check the shared agent limit." in body
    assert "restart_session" not in body
    assert "other-service" not in body


def test_claim_and_link_refuse_a_callers_transaction(database):
    from herdr_engineering.control_plane.watcher_issues import claim, linked

    _, conn, run = database
    escalation = paused(database)
    run(conn.execute("BEGIN"))
    try:
        with pytest.raises(RuntimeError, match="claims must commit"):
            run(claim(conn, escalation, OWNER))
        with pytest.raises(RuntimeError, match="receipts must commit"):
            run(linked(conn, escalation, "berlinguyinca/agar", 34))
    finally:
        run(conn.execute("ROLLBACK"))
    assert run(conn.fetchval("SELECT count(*) FROM watcher_issue_receipt")) == 0


@pytest.mark.parametrize("number", [0, -1, 2**63, True, "34", None])
def test_invalid_issue_number_is_rejected_before_the_receipt_changes(database, number):
    from herdr_engineering.control_plane.watcher_issues import claim, linked

    _, conn, run = database
    escalation = paused(database)
    draft = run(claim(conn, escalation, OWNER))
    with pytest.raises(ValueError, match="invalid issue number"):
        run(linked(conn, escalation, draft["repo"], number))
    assert run(conn.fetchval("SELECT issue_number FROM watcher_issue_receipt")) is None


def test_link_without_a_claim_is_rejected(database):
    from herdr_engineering.control_plane.watcher_issues import linked

    _, conn, run = database
    with pytest.raises(ValueError, match="no matching open receipt"):
        run(linked(conn, uuid4(), "berlinguyinca/agar", 34))


def test_draft_names_interruptions_apart_from_target_failures(database):
    from herdr_engineering.control_plane.watcher_issues import claim

    _, conn, run = database
    rule = replace(approved(database), limit=9)
    gate = WatcherGate(conn)
    for n, code in enumerate(("revoked", "cancelled", "error", "error")):
        held = run(gate.reserve(rule, f"operation-{n}"))
        run(gate.finish(held.attempt_id, failure_code=code))
    escalation = run(conn.fetchval("SELECT escalation_id FROM watcher_escalation"))
    body = run(claim(conn, escalation, OWNER))["body"]
    states = [line.rsplit("  ", 1)[1] for line in body.splitlines() if line.startswith("- ")]
    assert states == ["failed", "failed", "interrupted", "interrupted"]
