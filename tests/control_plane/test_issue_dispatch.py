"""Explicit worker receipts on private PostgreSQL. No remote GitHub calls."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from herdr_engineering.control_plane.issue_dispatch import Access, IssueLedger
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database
REPO = "github.com/org/app"
SENDER = Access("dev-fleet", "queue", frozenset({REPO}), may_dispatch=True)
WORKER = Access("dev-fleet", "agent", frozenset({REPO}))
OTHER = replace(WORKER, actor="another")


def test_retries_reassignment_and_explicit_receipts(database):
    _, conn, run = database
    ledger = IssueLedger(conn)

    async def send(attempt=1, recipient="agent", event="assign", at=1000):
        return await ledger.send(
            SENDER,
            repository=REPO,
            number=12,
            attempt=attempt,
            recipient=recipient,
            event=event,
            at=at,
            threshold=3600,
        )

    assert run(send())["state"] == "sent"
    first = run(send())
    assert first["accepted_ms"] is None

    async def ack(state, event, at, actor=WORKER, attempt=1):
        return await ledger.receipt(
            actor, dispatch=first["dispatch"], attempt=attempt, state=state, event=event, at=at
        )

    with pytest.raises(PermissionError):
        run(ack("accepted", "a", 1200, OTHER))
    for event in ("closed", "comment", "assigned", "claimed"):
        with pytest.raises(ValueError):
            run(ack(event, event, 1300))
    assert run(ack("running", "started", 2000))["state"] == "running"
    assert run(ack("accepted", "a", 1200))["state"] == "running"
    assert run(ack("accepted", "a", 1200))["accepted_ms"] == 1200
    with pytest.raises(ValueError):
        run(ack("done", "a", 1200))
    assert run(ack("done", "finished", 2300))["state"] == "done"
    with pytest.raises(ValueError):
        run(ack("declined", "other", 2400))
    second = run(send(2, "another", "reopened", 3000))
    assert second["dispatch"] == first["dispatch"] and second["accepted_ms"] is None
    assert run(ack("declined", "no", 3400, OTHER, 2))["state"] == "declined"
    assert run(ledger.read(WORKER, first["dispatch"], 1))["state"] == "done"
    with pytest.raises(PermissionError):
        run(ledger.read(WORKER, first["dispatch"], 2))
    for denied in (replace(SENDER, repositories=frozenset()), replace(SENDER, tenant="other")):
        with pytest.raises(PermissionError):
            run(ledger.read(denied, first["dispatch"], 1))
    validator = Draft202012Validator(
        json.loads(
            (
                Path(__file__).resolve().parents[2] / "docs/contracts/router-event.schema.json"
            ).read_text()
        )
    )
    for observation in run(ledger.events(SENDER, first["dispatch"], 1)):
        validator.validate(observation)
        assert "org/app" not in json.dumps(observation)


def test_only_current_recipient_can_act_after_supersession(database):
    _, conn, run = database
    ledger = IssueLedger(conn)

    async def send(attempt, recipient, at):
        return await ledger.send(
            SENDER,
            repository=REPO,
            number=12,
            attempt=attempt,
            recipient=recipient,
            event=f"assignment-{attempt}",
            at=at,
            threshold=600,
        )

    row = run(send(1, "agent", 1000))
    with pytest.raises(ValueError):
        run(send(3, "another", 1800))
    run(send(2, "another", 2000))
    with pytest.raises(ValueError):
        run(
            ledger.receipt(
                WORKER, dispatch=row["dispatch"], attempt=1, state="done", event="late", at=3000
            )
        )
    assert run(ledger.read(SENDER, row["dispatch"], 1))["superseded"]
    assert run(ledger.read(OTHER, row["dispatch"], 2))["state"] == "sent"


def test_retry_has_a_distinct_event_and_cannot_predate_existing_activity(database):
    _, conn, run = database
    ledger = IssueLedger(conn)

    async def send(event, when):
        return await ledger.send(
            SENDER,
            repository=REPO,
            number=9,
            attempt=1 if when == 1000 else 2,
            recipient=WORKER.actor,
            event=event,
            at=when,
            threshold=120,
        )

    initial = run(send("dispatch", 1000))
    run(
        ledger.receipt(
            WORKER,
            dispatch=initial["dispatch"],
            attempt=1,
            state="running",
            at=2000,
            event="started",
        )
    )
    with pytest.raises(ValueError):
        run(send("new", 1500))
    with pytest.raises(ValueError):
        run(send("dispatch", 3000))
    assert run(send("reassign", 3100))["sent_ms"] == 3100


def test_acceptance_never_downgrades_running_work(database):
    _, conn, run = database
    ledger = IssueLedger(conn)
    row = run(
        ledger.send(
            SENDER,
            repository=REPO,
            number=20,
            attempt=1,
            recipient=WORKER.actor,
            event="send",
            at=1000,
            threshold=10,
        )
    )
    for state, stamp in (("running", 1500), ("accepted", 1700)):
        row = run(
            ledger.receipt(
                WORKER, dispatch=row["dispatch"], attempt=1, state=state, at=stamp, event=state
            )
        )
    assert row["state"] == "running" and row["accepted_ms"] == 1700
