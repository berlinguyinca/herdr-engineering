"""Readers of stored ``mission`` rows, before and after the scope and node kind were retired.

``fixtures/retired_scope_readers.json`` holds what each principal could read through the graph BEFORE the change
(recorded by running ``collect_all`` against ``graph.py`` of commit 19dc1819e). Every reader set here must be a
subset of it, and the only facts that may disappear are mission-KIND nodes (and what hangs on them) for readers
who are not operators.
"""
import json
from datetime import datetime
from pathlib import Path

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.graph import GraphProjection
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_projection_checkpoint_e2e import DSN, durable  # noqa: F401

database = private_database

BEFORE = Path(__file__).parent / "fixtures" / "retired_scope_readers.json"

CONTEXTS = frozenset({("room", "r1", None)})
WRITER = {"kind": "agent", "id": "key:writer", "authenticated_by": "api_key"}
OTHER = {"kind": "agent", "id": "key:other", "authenticated_by": "api_key"}
ACCESS = {"rooms": frozenset({"r1", "r2"}), "room_ws": frozenset({("r1", "w1")}), "room_missions": frozenset({("r1", "m1")})}
NO_ACCESS = {"rooms": frozenset(), "room_ws": frozenset(), "room_missions": frozenset()}
PRINCIPALS = {
    "operator": {"kind": "operator", "id": "key:op", "authenticated_by": "api_key"},
    "member_in_room": {"kind": "member", "id": "user:alice", "authenticated_by": "collab", "access": ACCESS},
    "member_without_room": {"kind": "member", "id": "user:bob", "authenticated_by": "collab", "access": NO_ACCESS},
    "guest": {"kind": "guest", "id": "user:guest", "authenticated_by": "collab", "access": ACCESS},
    "ingest_key": {"kind": "ingest", "id": "key:ingest", "authenticated_by": "api_key"},
    "writer": WRITER,
    "other_writer": OTHER,
    "peer": {"kind": "peer", "id": "peer:acme:aaaaaaaaaaaa", "authenticated_by": "peer_key"},
    "external_agent": {"kind": "external", "id": "external:agent_x", "authenticated_by": "collab"},
    "room_service": {"kind": "collab", "id": "collab:room:r1", "authenticated_by": "collab"},
}

PRIVATE = ("private", {})
BARE = ("mission", {})
CTX = ("mission", {"room_id": "r1", "mission_id": "m1"})
CTX_WS = ("mission", {"room_id": "r1", "mission_id": "m1", "workspace_id": "w1"})
CTX2 = ("mission", {"room_id": "r1", "mission_id": "m2"})
ROOM = ("room", {"room_id": "r1"})
ROOM_WS = ("room", {"room_id": "r1", "workspace_id": "w1"})
BARE_ROOM = ("room", {})
ORG = ("org", {})


def stored_events() -> list[dict]:
    """Rows as a rebuild reads them back: nothing here passes live admission."""
    out: list[dict] = []

    def add(event_type, payload, scope, actor=WRITER):
        n = len(out) + 1
        out.append({"event_id": f"ev-{n}", "source": "pi", "source_sequence": n, "event_type": event_type,
                    "payload": payload, "visibility_scope": scope[0], **scope[1], "actor": actor,
                    "ingest_timestamp": f"2026-11-01T10:{n // 60:02d}:{n % 60:02d}+00:00", "lineage_seq": n})

    def node(node_id, scope, actor=WRITER, **fields):
        add("node.upsert", {"node_type": node_id.split(":")[0], "node_id": node_id, "label": "l", **fields},
            scope, actor)

    def edge(edge_type, a, b, scope, event_type="edge.add", **extra):
        add(event_type, {"edge_type": edge_type, "from_id": a, "to_id": b, **extra}, scope)

    for name, scope in (("private", PRIVATE), ("bare", BARE), ("ctx", CTX), ("ctx_ws", CTX_WS), ("room", ROOM),
                        ("bare_room", BARE_ROOM), ("org", ORG)):
        node(f"mission:{name}", scope)
        node(f"task:{name}", scope)
    for name, first, second in (("ctx_room", CTX, ROOM), ("room_ctx", ROOM, CTX), ("ctx_org", CTX, ORG),
                                ("org_ctx", ORG, CTX), ("ctx_private", CTX, PRIVATE), ("bare_room_ctx", BARE_ROOM, CTX),
                                ("bare_ctx_room", BARE, ROOM), ("ctx_ws_room_ws", CTX_WS, ROOM_WS),
                                ("two_missions", CTX, CTX2), ("same_mission", CTX, CTX_WS)):
        node(f"task:{name}", first)
        node(f"task:{name}", second, attrs={"k": "v"})
    # commons: each writer's own values stay behind that writer's label
    node("pr:mixed", CTX, label="from mission")
    node("pr:mixed", ROOM, actor=OTHER, label="from room")
    node("pr:only", CTX)
    node("pr:bare", BARE)
    # one writer with four mission labels and a room label: only four labels are remembered
    for mission in ("m1", "m2", "m3", "m4"):
        node("pr:crowded", ("mission", {"room_id": "r1", "mission_id": mission}))
    node("pr:crowded", ROOM)
    # neighbours
    for name in ("a", "b", "c", "d"):
        node(f"task:{name}", ROOM)
    edge("dependency", "task:a", "task:b", CTX)
    edge("dependency", "mission:room", "task:a", ROOM)
    edge("dependency", "mission:ctx", "task:b", ORG)
    edge("dependency", "task:c", "task:d", ROOM)
    edge("dependency", "task:c", "task:d", CTX, "edge.remove", reason="gone", attrs={"writer": WRITER["id"]})
    edge("spawn", "task:a", "task:c", ROOM)
    edge("spawn", "task:a", "task:d", ORG)
    edge("spawn", "task:bare", "task:a", BARE)
    return out


def _walk(value, key):
    if isinstance(value, dict):
        for k, v in value.items():
            if k == key and isinstance(v, str):
                yield v
            yield from _walk(v, key)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v, key)


def collect(graph, principal, events) -> set[str]:
    """Every fact ``principal`` can read, through every graph read."""
    facts: set[str] = set()
    ids = sorted({p[k] for e in events for p in [e["payload"]] for k in ("node_id", "from_id", "to_id") if k in p})
    types = sorted({i.split(":")[0] for i in ids})

    def edges(view, where):
        for e in view.get("edges", ()):
            facts.add(f"{where}:{e['edge_type']}:{e['from_id']}>{e['to_id']}" + (":removed" if e["removed"] else ""))
            if e.get("removal"):
                facts.add(f"removal:{e['from_id']}>{e['to_id']}={e['removal']['reason']}")

    def nodes(view, where):
        for n in view.get("nodes", ()):
            facts.add(f"{where}:{n['id']}")
            if n["label"] is not None:
                facts.add(f"label:{n['id']}={n['label']}")
            for k, v in n["attrs"].items():
                facts.add(f"attr:{n['id']}.{k}={v}")
            for label in _walk(n.get("contributions") or {}, "value"):
                facts.add(f"contribution:{n['id']}={label}")

    for nid in ids:
        try:
            got = graph.get_node(principal, nid)
        except KeyError:
            continue
        nodes({"nodes": [got["node"]]}, "node")
        edges(got, "edge")
        near = graph.neighborhood(principal, nid, depth=2)
        nodes(near, "near")
        edges(near, "near-edge")
        if graph.node_context(principal, nid) is not None:
            facts.add(f"context:{nid}")
    for e in events:
        p = e["payload"]
        if "from_id" not in p:
            continue
        try:
            graph.get_edge(principal, p["edge_type"], p["from_id"], p["to_id"])
        except KeyError:
            continue
        facts.add(f"get_edge:{p['edge_type']}:{p['from_id']}>{p['to_id']}")
    for node_type in types:
        nodes(graph.list_nodes(principal, node_type, limit=500), "list")
        nodes(graph.list_nodes(principal, node_type, limit=500, contexts=CONTEXTS), "room-list")
    room = graph.room_graph(principal, CONTEXTS, limit=500)
    nodes(room, "room")
    edges(room, "room-edge")
    for event in graph.room_ledger(principal, CONTEXTS, limit=500)["events"]:
        facts.add(f"ledger:{event['event_id']}")
    for step in range(0, len(events) + 1, 7):
        past = graph.room_lineage(principal, CONTEXTS, step=step, limit=500)
        nodes(past, "replay")
        edges(past, "replay-edge")
    timeline = graph.room_timeline(principal, CONTEXTS)
    for lane in timeline["lanes"]:
        facts.add(f"lane:{lane['node_id']}")
    for marker in timeline["markers"]:
        facts.add(f"marker:{marker['from_id']}>{marker['to_id']}")
    return facts


def collect_all(graph_class, events) -> dict[str, list[str]]:
    graph = graph_class()
    for event in events:
        graph.apply(event)
    return {name: sorted(collect(graph, principal, events)) for name, principal in PRINCIPALS.items()}


@pytest.fixture(scope="module")
def readers():
    before = json.loads(BEFORE.read_text())
    after = collect_all(GraphProjection, stored_events())
    return {k: set(v) for k, v in before.items()}, {k: set(v) for k, v in after.items()}


@pytest.mark.parametrize("name", sorted(PRINCIPALS))
def test_nobody_reads_more_than_before(readers, name):
    before, after = readers
    assert after[name] - before[name] == set()


@pytest.mark.parametrize("name", sorted(set(PRINCIPALS) - {"operator"}))
def test_stored_mission_nodes_are_hidden_from_everyone_but_operators(readers, name):
    _, after = readers
    assert [f for f in after[name] if "mission:" in f] == []


def test_operators_read_exactly_what_they_read_before(readers):
    before, after = readers
    assert after["operator"] == before["operator"]
    assert any("mission:" in f for f in after["operator"])


@pytest.mark.parametrize("name", sorted(PRINCIPALS))
def test_only_facts_about_mission_nodes_disappear(readers, name):
    before, after = readers
    gone = before[name] - after[name]
    # pages and ledgers number what is left, so only facts that name a mission node, or the ledger entry of one, go
    about_nodes = {f"ledger:{e['event_id']}" for e in stored_events()
                   if "mission:" in json.dumps(e["payload"])}
    assert [f for f in gone if "mission:" not in f and f not in about_nodes] == []


def test_rebuild_order_does_not_change_the_readers():
    events = stored_events()
    forward = collect_all(GraphProjection, events)
    backward = GraphProjection()
    for event in reversed(events):
        backward.apply(event)
    for name in ("operator", "member_in_room", "writer"):
        current = {f for f in collect(backward, PRINCIPALS[name], events)
                   if f.split(":")[0] in ("node", "get_edge", "list", "context")}
        assert current == {f for f in forward[name] if f.split(":")[0] in ("node", "get_edge", "list", "context")}


def _assert_readers_unchanged(graph):
    before = json.loads(BEFORE.read_text())
    events = stored_events()
    direct = collect_all(GraphProjection, events)
    for name, principal in PRINCIPALS.items():
        facts = collect(graph, principal, events)
        assert facts - set(before[name]) == set(), name
        assert facts == set(direct[name]), name


def _stored_row(event):
    stamp = datetime.fromisoformat(event["ingest_timestamp"])
    return {"event_id": event["event_id"], "sequence": event["source_sequence"], "event_type": event["event_type"],
            "entity_type": "lineage", "entity_id": event["payload"].get("node_id") or event["payload"]["from_id"],
            "source": event["source"], "source_sequence": event["source_sequence"], "actor": event["actor"],
            "visibility_scope": event["visibility_scope"], "room_id": event.get("room_id"),
            "mission_id": event.get("mission_id"), "workspace_id": event.get("workspace_id"),
            "payload": {**event["payload"], "_envelope": {"lineage_seq": event["lineage_seq"]}},
            "source_timestamp": stamp, "ingest_timestamp": stamp, "schema_version": 2}


def _insert(run, conn, events):
    for event in events:
        row = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in _stored_row(event).items()}
        run(conn.execute(f"INSERT INTO fabric_events({','.join(row)}) VALUES({','.join(f'${n + 1}' for n in range(len(row)))})",
                         *row.values()))


@pytest.mark.skipif(not DSN, reason="dedicated HERDR_PERF_PG_DSN required")
def test_a_checkpoint_restore_keeps_the_labels_of_stored_rows(durable):  # noqa: F811
    conn, run, recover = durable
    events = stored_events()
    _insert(run, conn, events[:-20])
    recover(publish=True)
    _insert(run, conn, events[-20:])
    repo, source = recover()[:2]
    assert source.recovery_info["tail_events"] > 0
    _assert_readers_unchanged(repo.graph)


def test_a_journal_load_keeps_the_labels_of_stored_rows(database):
    """The context id is part of a stored label: without it several labels fold into one and a cut one comes back."""
    _, conn, run = database
    _insert(run, conn, stored_events())
    repo = ControlPlaneRepo()
    load_into(repo, PostgresSource(conn, run=run, use_checkpoints=False))
    _assert_readers_unchanged(repo.graph)
    again = ControlPlaneRepo()
    again.import_state(repo.export_state())
    _assert_readers_unchanged(again.graph)
