"""Validate the proposed board input without contacting any deployment."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

CONTRACT = Path(__file__).resolve().parents[1] / "docs/contracts/router-event.schema.json"


@pytest.fixture(scope="module")
def validator():
    schema = json.loads(CONTRACT.read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def event():
    return dict(
        version=1,
        tenant="org",
        dispatch="work-1",
        attempt=1,
        source_event="evt-1",
        path="agar",
        task_ref="task-1",
        sender="a",
        recipient="b",
        state="sent",
        occurred_ms=1000,
        observed_ms=1100,
        threshold_seconds=900,
    )


@pytest.mark.parametrize("path", ["agar", "autospec", "github", "muse"])
@pytest.mark.parametrize(
    "state",
    [
        "sent",
        "accepted",
        "running",
        "done",
        "declined",
        "blocked",
        "failed",
        "expired",
        "cancelled",
    ],
)
def test_event(validator, path, state):
    validator.validate(dict(event(), path=path, state=state))


@pytest.mark.parametrize(
    "change",
    [
        dict(room="private"),
        dict(task_ref="https://example.org"),
        dict(sender=""),
        dict(attempt=0),
        dict(tenant=None),
        dict(path="chat"),
        dict(state="claimed"),
        dict(threshold_seconds=0),
        dict(occurred_ms=-1),
        dict(version=2),
    ],
)
def test_reject_ambiguous_or_unscoped_events(validator, change):
    assert not validator.is_valid({**event(), **change})


def test_all_fields_required(validator):
    for key in event():
        row = event()
        del row[key]
        assert not validator.is_valid(row)
