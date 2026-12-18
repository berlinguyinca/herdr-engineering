"""High-volume agent lifecycle events (context.metric, tool.*) honour the raw retention window in the projection
capsule; session.* and every other lifecycle kind are kept; derived Agent Operations state does not change.

Real repo, real ingest, real capsule codec (no mocks)."""
from __future__ import annotations

import datetime as dt
from collections import Counter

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


class Feed:
    def __init__(self, repo):
        self.repo, self.n = repo, 0

    def add(self, event_type, age_days, *, agent="a1", session="s1", entity_type="lifecycle", **payload):
        self.n += 1
        IngestService(self.repo).ingest(
            {"schema_version": 2, "event_id": f"lc-{self.n:03d}", "source": "pi", "source_sequence": self.n,
             "entity_type": entity_type, "entity_id": agent, "event_type": event_type,
             "occurred_at": _iso(NOW - age_days * DAY), "visibility_scope": "org", "agent_id": agent,
             "session_id": session, "provenance": "observed", "payload": dict(payload)}, OPERATOR)


def populate(repo):
    feed = Feed(repo)
    # a1: a long-lived busy session; old and recent history of every kind
    feed.add("session.started", 10)
    feed.add("model.selected", 10)
    for age in (9, 8, 7):
        feed.add("context.metric", age, context_used=age, context_limit=100)
        feed.add("tool.started", age)
        feed.add("tool.ended", age)
    feed.add("tool.failed", 6)
    feed.add("context.metric", 1, context_used=55, context_limit=100)
    feed.add("tool.started", 1)
    feed.add("tool.ended", 1)
    # a2 (another entity type): went quiet 9 days ago after a failure; its last state and context are old
    feed.add("session.started", 10, agent="a2", session="s2", entity_type="session")
    feed.add("context.metric", 9, agent="a2", session="s2", entity_type="session", context_used=7, context_limit=50)
    feed.add("context.metric", 8, agent="a2", session="s2", entity_type="session", context_used=9, context_limit=50)
    feed.add("tool.started", 8, agent="a2", session="s2", entity_type="session")
    feed.add("tool.failed", 8, agent="a2", session="s2", entity_type="session")
    # a3: ended long ago; tool events are all older than its session.ended -> nothing of them is current truth
    feed.add("session.started", 10, agent="a3", session="s3")
    feed.add("tool.started", 9, agent="a3", session="s3")
    feed.add("tool.ended", 9, agent="a3", session="s3")
    feed.add("session.ended", 8, agent="a3", session="s3")


def kinds(repo):
    return sorted(e["event_type"] for stream in repo._events.values() for e in stream)


def agents(repo):
    return AgentOpsService(repo).snapshot(Viewer(operator=True))["agents"]


def refs(repo):
    return Counter((t, i, e["sequence"]) for (t, i), stream in repo._events.items() for e in stream)


def test_old_high_volume_kinds_are_dropped_and_recent_and_session_kinds_kept():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    before = kinds(repo)
    repo.bound_projection_streams()
    after = kinds(repo)
    assert len(after) < len(before)
    # recent high-volume events are all still there
    stamps = [e["source_timestamp"] for s in repo._events.values() for e in s if e["event_type"] in TRIMMED]
    old = [t for t in stamps if t < _iso(NOW - 4 * DAY)]
    recent = [t for t in stamps if t >= _iso(NOW - 4 * DAY)]
    assert len(recent) == 3                     # a1's three newest events
    assert len(old) == 2                        # a2's newest context.metric and newest state event (tool.failed)
    for kind in ("session.started", "session.ended", "model.selected"):
        assert after.count(kind) == before.count(kind)


def test_trim_returns_the_number_removed_and_order_drops_exactly_those_references():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    cutoff = dt.datetime.fromtimestamp(NOW, dt.UTC) - dt.timedelta(days=4)
    streams_before, order_before = refs(repo), Counter(tuple(r) for r in repo._event_order)
    removed = repo.trim_lifecycle_events(cutoff)
    assert removed > 0
    gone = streams_before - refs(repo)
    assert sum(gone.values()) == removed
    assert Counter(tuple(r) for r in repo._event_order) == order_before - gone
    assert repo.trim_lifecycle_events(cutoff) == 0


def test_derived_agent_state_is_unchanged():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    before = agents(repo)
    repo.bound_projection_streams()
    after = agents(repo)
    assert after == before
    by_id = {a["agent_id"]: a for a in after}
    assert by_id["a1"]["context"]["used"] == 55
    assert by_id["a2"]["context"]["used"] == 9          # newest context.metric older than the window is kept
    assert by_id["a2"]["state"] == "attention"          # its newest state event (tool.failed) is kept


def test_quiet_session_keeps_only_its_newest_context_metric_and_state_event():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    repo.bound_projection_streams()
    a2 = [e["event_type"] for e in repo._events[("session", "a2")] if e["event_type"] in TRIMMED | {"session.started"}]
    assert a2 == ["session.started", "context.metric", "tool.failed"]
    a3 = [e["event_type"] for e in repo._events[("lifecycle", "a3")]]
    assert a3 == ["session.started", "session.ended"]       # the tool events are superseded by session.ended


def test_capsule_carries_the_bounded_lifecycle_streams():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    unbounded = sum(len(s) for s in repo._events.values())
    capsule = capture_projection(repo, {name: {} for name in CORE_FIELDS}, coverage={})
    carried = [e["event_type"] for s in capsule["repo"]["events"].values() for e in s]
    assert len(carried) < unbounded
    assert carried.count("session.ended") == 1
    assert carried.count("session.started") >= 2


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


def test_old_failure_streak_on_a_quiet_session_keeps_its_drift_signal():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    feed = Feed(repo)
    feed.add("session.started", 10, agent="a4", session="s4")
    feed.add("tool.failed", 9, agent="a4", session="s4")        # interrupted by a success: not a streak
    feed.add("tool.ended", 9, agent="a4", session="s4")
    for age in (8, 7.9, 7.8, 7.7):                              # four consecutive failures, then quiet
        feed.add("tool.started", age, agent="a4", session="s4")
        feed.add("tool.failed", age, agent="a4", session="s4")
    before = AgentOpsService(repo).snapshot(Viewer(operator=True))
    (agent,) = before["agents"]
    assert any(d["kind"] == "repeated_tool_failures" for d in agent["drift"])
    removed = repo.trim_lifecycle_events(dt.datetime.fromtimestamp(NOW, dt.UTC) - dt.timedelta(days=4))
    assert removed > 0                                          # the old success run and the starts are dropped
    kinds_left = [e["event_type"] for s in repo._events.values() for e in s]
    assert kinds_left.count("tool.failed") == 4 and "tool.ended" not in kinds_left
    after = AgentOpsService(repo).snapshot(Viewer(operator=True))
    assert after["counts"]["events"] < before["counts"]["events"]      # only the event tally shrinks
    for snap in (before, after):
        snap["counts"] = {k: v for k, v in snap["counts"].items() if k != "events"}
    assert after == before


def test_order_drops_the_right_occurrence_when_two_events_share_a_sequence():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    populate(repo)
    stream = repo._events[("lifecycle", "a1")]
    twin = dict(stream[-1], event_id="twin", sequence=stream[3]["sequence"], event_type="tool.started",
                source_timestamp=_iso(NOW - 0.5 * DAY))
    stream.append(twin)                                         # a recent event sharing an old event's sequence
    repo._event_order.append(("lifecycle", "a1", twin["sequence"]))
    old_ref_index = [tuple(r) for r in repo._event_order].index(("lifecycle", "a1", twin["sequence"]))
    repo.trim_lifecycle_events(dt.datetime.fromtimestamp(NOW, dt.UTC) - dt.timedelta(days=4))
    # the old occurrence (earlier in the order) was removed, the later one stays at the end
    assert tuple(repo._event_order[-1]) == ("lifecycle", "a1", twin["sequence"])
    assert [tuple(r) for r in repo._event_order].count(("lifecycle", "a1", twin["sequence"])) == 1
    assert old_ref_index >= 0
