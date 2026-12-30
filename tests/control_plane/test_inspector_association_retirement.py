"""Open inspector associations only from the supported session context."""

import json
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane.inspector import InspectorStore, SnapshotStale


def test_retired_binding_is_absent_from_live_and_replayed_inspector():
    row = {"kind": "association", "branch": "feature", "mission_id": "obsolete", "handoff_id": "h"}
    store = InspectorStore()
    store.ingest("s", row)
    restored = InspectorStore()
    stamp = datetime.now(UTC).isoformat()
    assert (
        restored.hydrate(
            [
                {
                    "entity_id": "s",
                    "event_type": "inspector.association",
                    "sequence": 1,
                    "source_timestamp": stamp,
                    "ingest_timestamp": stamp,
                    "payload": row,
                }
            ]
        )
        == 1
    )
    for projection in (store, restored):
        assert projection.query("s", "operator")["summary"]["association"] == {
            "branch": "feature",
            "handoff_id": "h",
            "_flags": {"redacted": False, "truncated": False},
        }
        assert "mission_id" not in json.dumps(projection.export_checkpoint())
        assert "mission_id" not in json.dumps(projection.query("s", "viewer"))


@pytest.mark.parametrize("destination", ["summary", "event"])
def test_retired_snapshot_fields_cannot_reappear_after_restore(destination):
    store = InspectorStore()
    store.ingest("s", {"kind": "association", "branch": "feature"})
    for state, read in [
        (store.export_state(), store.load_state),
        (store.export_checkpoint(), store.restore_checkpoint),
    ]:
        session = state["sessions"][0]
        values = session["assoc"] if destination == "summary" else session["events"][0]["data"]
        values["mission_id"] = "obsolete"
        with pytest.raises((SnapshotStale, ValueError)):
            read(state)
        assert store.query("s")["summary"]["association"] == {
            "branch": "feature",
            "_flags": {"redacted": False, "truncated": False},
        }


@pytest.mark.parametrize("name", ["issue", "pr"])
@pytest.mark.parametrize("field", ["url", "number", "repo"])
@pytest.mark.parametrize("destination", ["summary", "event"])
def test_retired_binding_cannot_enter_nested_recovered_references(name, field, destination):
    store = InspectorStore()
    store.ingest(
        "s",
        {
            "kind": "association",
            name: {"number": 7, "url": "https://example.org", "repo": "org/app"},
        },
    )
    for state, read in [
        (store.export_state(), store.load_state),
        (store.export_checkpoint(), store.restore_checkpoint),
    ]:
        row = state["sessions"][0]
        values = row["assoc"] if destination == "summary" else row["events"][0]["data"]
        values[name][field] = {"mission_id": "obsolete"}
        with pytest.raises((SnapshotStale, ValueError)):
            read(state)
        assert "mission_id" not in json.dumps(store.query("s", "viewer"))


def test_durable_pages_remove_retired_association_fields_including_nested_values():
    from herdr_engineering.control_plane.inspector_history import entries_from_rows

    data = {
        "kind": "association",
        "branch": "feature",
        "mission_id": "obsolete",
        "issue": {"number": 3, "repo": "org/app", "url": {"mission_id": "obsolete"}},
    }
    [entry] = entries_from_rows(
        [{"payload": data, "event_id": "old", "source_timestamp": "2026-01-01T00:00:00Z"}]
    )
    assert entry["data"]["branch"] == "feature"
    assert entry["data"]["issue"]["number"] == 3
    assert "mission_id" not in json.dumps(entry)
    assert data["mission_id"] == "obsolete"


def test_live_reference_fields_do_not_stringify_nested_objects():
    store = InspectorStore()
    store.ingest(
        "s",
        {
            "kind": "association",
            "worktree": {"mission_id": "obsolete"},
            "pr": {"repo": {"mission_id": "obsolete"}, "number": 7},
        },
    )
    assert "mission_id" not in json.dumps(store.query("s", "operator"))
