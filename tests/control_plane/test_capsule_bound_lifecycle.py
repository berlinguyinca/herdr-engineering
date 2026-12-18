"""High-volume agent lifecycle events (context.metric, tool.*) honour the raw retention window in the projection
capsule; session.* and every other lifecycle kind are kept; derived Agent Operations state does not change.

Real repo, real ingest, real capsule codec (no mocks)."""
from __future__ import annotations

import datetime as dt
from collections import Counter

import pytest

from herdr_engineering.control_plane import agent_ops
from herdr_engineering.control_plane.agent_ops import AgentOpsService, Viewer
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.repo import ControlPlaneRepo

DAY = 86400.0
NOW = dt.datetime(2026, 12, 17, 12, tzinfo=dt.UTC).timestamp()
OPERATOR = {"kind": "operator", "id": "key:op", "authenticated_by": "api_key"}
TRIMMED = {"context.metric", "tool.started", "tool.ended", "tool.failed"}


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.UTC).isoformat()


@pytest.fixture(autouse=True)
def small_tail(monkeypatch):
    """The projection reads a stream's newest _ENVELOPE_TAIL events in full; shrink it so fixtures can fill it."""
    monkeypatch.setattr(agent_ops, "_ENVELOPE_TAIL", 6)


def snapshot(repo):
    """The whole Agent Operations snapshot (agents, tasks, drift, ...) except the tally of stored events."""
    snap = AgentOpsService(repo).snapshot(Viewer(operator=True))
    snap["counts"] = {k: v for k, v in snap["counts"].items() if k != "events"}
    return snap


def cut(repo):
    return repo.trim_lifecycle_events(dt.datetime.fromtimestamp(NOW, dt.UTC) - dt.timedelta(days=4))


class Feed:
    def __init__(self, repo):
        self.repo, self.n = repo, 0

    def add(self, event_type, age_days, *, agent="a1", session="s1", entity_type="lifecycle", extra=None, **payload):
        self.n += 1
        IngestService(self.repo).ingest(
            {"schema_version": 2, "event_id": f"lc-{self.n:03d}", "source": "pi", "source_sequence": self.n,
             "entity_type": entity_type, "entity_id": agent, "event_type": event_type,
             "occurred_at": _iso(NOW - age_days * DAY), "visibility_scope": "org", "agent_id": agent,
             "session_id": session, "provenance": "observed", "payload": dict(payload), **(extra or {})}, OPERATOR)


def populate(repo):
    feed = Feed(repo)
    # a1: a busy session. Its newest 6 events (the tail) include old tool events that carry a task and a label.
    feed.add("session.started", 10)
    feed.add("model.selected", 10)
    for age in (9, 8, 7):
        feed.add("context.metric", age, context_used=age, context_limit=100)
        feed.add("tool.started", age, extra={"task_id": f"T{age}", "sanitized_label": f"label {age}"})
        feed.add("tool.ended", age, extra={"task_id": f"T{age}"})
    feed.add("tool.failed", 6, extra={"task_id": "T6", "sanitized_label": "label 6"})
    feed.add("context.metric", 1, context_used=55, context_limit=100)
    feed.add("tool.started", 1)
    feed.add("tool.ended", 1)
    # a2 (another entity type): quiet since 8 days ago after a failure; its last state and context are old
    feed.add("session.started", 10, agent="a2", session="s2", entity_type="session")
    feed.add("context.metric", 9, agent="a2", session="s2", entity_type="session", context_used=7, context_limit=50)
    feed.add("context.metric", 8, agent="a2", session="s2", entity_type="session", context_used=9, context_limit=50)
    feed.add("tool.started", 8, agent="a2", session="s2", entity_type="session")
    feed.add("tool.failed", 8, agent="a2", session="s2", entity_type="session")
    # a3: ended long ago
    feed.add("session.started", 10, agent="a3", session="s3")
    feed.add("tool.started", 9, agent="a3", session="s3")
    feed.add("tool.ended", 9, agent="a3", session="s3")
    feed.add("session.ended", 8, agent="a3", session="s3")
    # a4: a failure streak on a quiet session, longer than its tail
    feed.add("session.started", 10, agent="a4", session="s4")
    for age in (8, 7.9, 7.8, 7.7, 7.6):
        feed.add("tool.started", age, agent="a4", session="s4")
        feed.add("tool.failed", age, agent="a4", session="s4")


def kinds(repo):
    return sorted(e["event_type"] for stream in repo._events.values() for e in stream)


def refs(repo):
    return Counter((t, i, e["sequence"]) for (t, i), stream in repo._events.items() for e in stream)


def test_snapshot_is_identical_after_the_trim_including_tasks_and_drift():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    before = snapshot(repo)
    assert {"T7", "T6"} <= {t["task_id"] for t in before["tasks"]}
    assert any(d["kind"] == "repeated_tool_failures" for a in before["agents"] for d in a["drift"])
    assert cut(repo) > 0
    assert snapshot(repo) == before
    by_id = {a["agent_id"]: a for a in before["agents"]}
    assert by_id["a1"]["context"]["used"] == 55
    assert by_id["a2"]["context"]["used"] == 9 and by_id["a2"]["state"] == "attention"


def test_events_in_the_tail_are_never_dropped_and_session_kinds_are_kept():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    tails = {key: [e["event_id"] for e in stream[-6:]] for key, stream in repo._events.items()}
    before = kinds(repo)
    repo.bound_projection_streams()
    after = kinds(repo)
    assert len(after) < len(before)
    for key, ids in tails.items():
        assert [e["event_id"] for e in repo._events[key]][-len(ids):] == ids
    for kind in ("session.started", "session.ended", "model.selected"):
        assert after.count(kind) == before.count(kind)


def test_a_stream_no_longer_than_the_tail_is_untouched():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    feed = Feed(repo)
    feed.add("session.started", 10, agent="q", session="sq")
    for age in (9, 8, 7, 6, 5):
        feed.add("tool.started", age, agent="q", session="sq", extra={"task_id": f"Q{age}"})
    before = snapshot(repo)
    assert cut(repo) == 0
    assert snapshot(repo) == before


def test_out_of_tail_history_keeps_only_what_carry_forward_picks():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    cut(repo)
    older = [e["event_type"] for e in repo._events[("lifecycle", "a1")][:-6]]
    # beyond the tail: the session kinds, plus the newest state event and the newest context.metric
    assert older == ["session.started", "model.selected", "tool.ended", "context.metric"]
    assert len(repo._events[("lifecycle", "a3")]) == 4              # no longer than the tail: untouched


def test_trim_returns_the_number_removed_and_order_drops_exactly_those_references():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    streams_before, order_before = refs(repo), Counter(tuple(r) for r in repo._event_order)
    removed = cut(repo)
    assert removed > 0
    gone = streams_before - refs(repo)
    assert sum(gone.values()) == removed
    assert Counter(tuple(r) for r in repo._event_order) == order_before - gone
    assert cut(repo) == 0


def test_order_drops_the_right_occurrence_when_two_events_share_a_sequence():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    stream = repo._events[("lifecycle", "a1")]
    shared = stream[4]["sequence"]                      # an old, droppable event (out of tail)
    twin = dict(stream[-1], event_id="twin", sequence=shared, event_type="tool.started",
                source_timestamp=_iso(NOW - 0.5 * DAY))
    stream.append(twin)                                 # a recent event sharing its sequence
    repo._event_order.append(("lifecycle", "a1", shared))
    positions = [i for i, r in enumerate(repo._event_order) if tuple(r) == ("lifecycle", "a1", shared)]
    assert len(positions) == 2
    cut(repo)
    assert "twin" in [e["event_id"] for e in repo._events[("lifecycle", "a1")]]
    assert len([r for r in repo._event_order if tuple(r) == ("lifecycle", "a1", shared)]) == 1
    assert tuple(repo._event_order[-1]) == ("lifecycle", "a1", shared)     # the later occurrence survived


def test_capsule_carries_the_bounded_lifecycle_streams():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    unbounded = sum(len(s) for s in repo._events.values())
    capsule = capture_projection(repo, {name: {} for name in CORE_FIELDS}, coverage={})
    carried = [e["event_type"] for s in capsule["repo"]["events"].values() for e in s]
    assert len(carried) < unbounded
    assert carried.count("session.ended") == 1


def test_nothing_is_trimmed_without_configured_retention():
    repo = ControlPlaneRepo(now=lambda: NOW)
    populate(repo)
    before = kinds(repo)
    repo.bound_projection_streams()
    assert kinds(repo) == before


def test_sweep_once_trims_lifecycle_events():
    from herdr_engineering.control_plane.api import ControlPlaneServer
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    before = len(repo._event_order)
    svr = ControlPlaneServer(repo, host="127.0.0.1", port=0, allow_open=True)
    try:
        svr.usage_retention["raw_retention_days"] = 4
        svr.sweep_once()
        assert len(repo._event_order) < before
    finally:
        svr.shutdown()
