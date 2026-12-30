"""Event contracts against the actual migrated PostgreSQL journal."""

from dataclasses import replace
from datetime import datetime

import pytest

from herdr_engineering.control_plane import events
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


def test_make_event_envelope():
    event = events.make_event("session", "s1", "SessionCreated", payload={"name": "x"}, session_id="s1")
    assert event.event_id and event.schema_version == 1
    assert event.entity_type == "session" and event.entity_id == "s1"
    assert isinstance(event.source_timestamp, datetime) and event.source_timestamp.tzinfo is not None
    with pytest.raises(TypeError):
        events.make_event("session", "s1", "SessionCreated", mission_id="old")


@pytest.mark.parametrize("version,trace", [(1, None), (2, None), (2, "test-trace")])
def test_append_serializes_dict_payload_to_json_and_read_decodes(database, version, trace):
    _, conn, run = database
    store = events.EventStore(conn)
    event = events.make_event("session", "s1", "SessionCreated",
                              payload={"a": 1, "nested": {"b": [1, 2]}}, session_id="s1")
    if version == 2:
        event = replace(event, schema_version=2, source="pi", source_sequence=3,
                        actor={"id": "writer"}, trace_id=trace)
    assert run(store.append(event)) is True
    assert isinstance(run(conn.fetchval("SELECT payload FROM fabric_events")), str)
    run(conn.execute("UPDATE fabric_events SET mission_id='old' WHERE event_id=$1", event.event_id))
    [restored] = run(store.read_stream("session", "s1"))
    assert not hasattr(restored, "mission_id")
    assert restored == event


def test_append_is_idempotent_and_sequences(database):
    _, conn, run = database
    store = events.EventStore(conn)
    event = events.make_event("session", "s1", "SessionCreated", session_id="s1")
    assert run(store.next_sequence("session", "s1")) == 0
    assert run(store.append(event)) is True
    assert run(store.append(event)) is False
    assert run(store.next_sequence("session", "s1")) == 1


def test_read_stream_ordered_and_resumable(database):
    _, conn, run = database
    store = events.EventStore(conn)
    for i in range(3):
        event = events.make_event("session", "s1", f"Event{i}", session_id="s1")
        run(store.append(replace(event, sequence=run(store.next_sequence("session", "s1")))))
    assert [e.sequence for e in run(store.read_stream("session", "s1"))] == [0, 1, 2]
    assert [e.sequence for e in run(store.read_stream("session", "s1", after=1))] == [2]
