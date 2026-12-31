"""The issue handoff is single-use, including after restart and uncertain publication."""

import asyncio
import json
from dataclasses import replace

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
