"""The ``mission`` scope and node kind take no new events; stored ones still replay.

Real Postgres and a real HTTP server, no mocks.
"""
import json
import threading

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.envelope import EnvelopeConflict, normalize_envelope
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_api import Client
from tests.control_plane.test_federation_p1 import AGENT, COLLAB, EXTERNAL, OP, OPEN, ROOM, World
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


class _AnyRoom:
    """lineage_key_scopes double: every key may address every room."""

    @staticmethod
    def get(_id, default=None):
        return {"rooms": ("*",)}


def body(node_id="task:a", scope="org", sequence=1, event_type="node.upsert", payload=None, **extra):
    payload = payload or {"node_type": node_id.split(":")[0], "node_id": node_id, "label": "l"}
    return {"schema_version": 2, "event_id": f"e-{sequence}", "source": "pi", "source_sequence": sequence,
            "entity_type": "lineage", "entity_id": payload.get("node_id") or payload.get("from_id"),
            "event_type": event_type, "payload": payload, "visibility_scope": scope,
            "occurred_at": "2026-11-12T10:00:00Z", **extra}


def assert_nothing_happened(repo):
    assert repo.export_state()["events"] == {}
    assert repo.ledger.export_checkpoint()["events"] == []
    assert repo.graph.snapshot()["nodes"] == {} and repo.graph.snapshot()["edges"] == {}


@pytest.mark.parametrize("who", [AGENT, OP, OPEN, COLLAB, EXTERNAL], ids=["agent", "operator", "open", "service",
                                                                          "external"])
@pytest.mark.parametrize("context", [{}, {"room_id": ROOM, "mission_id": "m1"}], ids=["bare", "contextual"])
def test_the_retired_scope_is_refused_for_every_writer(who, context):
    repo = ControlPlaneRepo()
    service = IngestService(repo, key_scopes=_AnyRoom())
    with pytest.raises(ValueError, match="visibility_scope is retired"):
        service.ingest(body(scope="mission", **context), who)
    assert_nothing_happened(repo)
    assert service.ingest(body(), who)["envelope"]["duplicate"] is False      # the sequence was not consumed


def test_a_peer_that_asks_for_the_retired_scope_is_refused():
    world = World()
    with pytest.raises(ValueError, match="visibility_scope is retired"):
        world.node("peer:acme.task-1", scope="mission")
    assert_nothing_happened(world.repo)
    world.node("peer:acme.task-1", scope="org")


NEW_NODE_EVENTS = [
    ("node.upsert", {"node_type": "mission", "node_id": "mission:m1", "label": "l"}),
    ("node.upsert", {"node_type": "mission", "node_id": "mission:m1"}),
    ("node.state", {"node_id": "mission:m1", "state": "done"}),
    ("edge.add", {"edge_type": "dependency", "from_id": "mission:m1", "to_id": "task:a"}),
    ("edge.add", {"edge_type": "dependency", "from_id": "task:a", "to_id": "mission:m1"}),
]


@pytest.mark.parametrize("who", [AGENT, OP, OPEN, COLLAB], ids=["agent", "operator", "open", "service"])
@pytest.mark.parametrize("event_type,payload", NEW_NODE_EVENTS, ids=["upsert", "ensure", "state", "from", "to"])
def test_the_retired_node_kind_takes_no_new_events(who, event_type, payload):
    repo = ControlPlaneRepo()
    with pytest.raises(ValueError, match="node kind is retired"):
        IngestService(repo, key_scopes=_AnyRoom()).ingest(body(event_type=event_type, payload=payload), who)
    assert_nothing_happened(repo)


@pytest.mark.parametrize("bad", [body(scope="mission"), body("mission:m1")], ids=["scope", "kind"])
def test_a_retired_write_over_http_is_a_400(bad):
    repo = ControlPlaneRepo()
    server = ControlPlaneServer(repo)
    threading.Thread(target=server.serve, daemon=True).start()
    server.wait_until_ready()
    try:
        status, response = Client(server.port).post("/api/v1/ingest", bad)
    finally:
        server.shutdown()
    assert status == 400 and b"retired" in response
    assert_nothing_happened(repo)


@pytest.mark.parametrize("bad", [body(scope="mission", mission_id="m1", room_id="r1"), body("mission:m1")],
                         ids=["scope", "kind"])
def test_a_retired_write_stores_no_row(database, bad):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    with pytest.raises(ValueError, match="retired"):
        IngestService(repo, key_scopes=_AnyRoom()).ingest(bad, AGENT)
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events")) == 0


@pytest.mark.parametrize("scope", ["private", "room", "org"])
def test_a_mission_id_on_another_scope_is_accepted_and_not_stored(database, scope):
    sink, conn, run = database
    sent = body(scope=scope, mission_id="old-mission", room_id="r1")
    repo = ControlPlaneRepo(sink=sink)
    service = IngestService(repo, key_scopes=_AnyRoom())
    assert service.ingest(sent, AGENT)["envelope"]["duplicate"] is False
    rows = [dict(r) for r in run(conn.fetch("SELECT * FROM fabric_events"))]
    assert rows and all(r["mission_id"] is None for r in rows)
    assert "old-mission" not in json.dumps(rows, default=str)
    # the digest still covers what was sent: a redelivery is a duplicate, a changed value is a conflict
    assert service.ingest(sent, AGENT)["envelope"]["duplicate"] is True
    with pytest.raises(EnvelopeConflict):
        service.ingest({**sent, "mission_id": "x"}, AGENT)
    restarted = IngestService(ControlPlaneRepo(sink=sink), key_scopes=_AnyRoom())
    assert restarted.ingest(sent, AGENT)["envelope"]["duplicate"] is True
    rebuilt = ControlPlaneRepo()
    load_into(rebuilt, PostgresSource(conn, run=run, use_checkpoints=False))
    assert rebuilt.graph.snapshot() == repo.graph.snapshot()


def test_rows_stored_with_the_retired_scope_and_kind_replay_as_they_were_applied(database):
    sink, conn, run = database
    live = ControlPlaneRepo(sink=sink)
    service = IngestService(live, key_scopes=_AnyRoom())
    # written the way the previous version wrote them: past admission, straight to the row and the projection
    for n, (node_id, scope, context) in enumerate((
            ("mission:m1", "mission", {"room_id": "r1", "mission_id": "m1"}),
            ("mission:m1", "room", {"room_id": "r1"}),
            ("task:a", "mission", {"mission_id": "m1"}),
            ("task:b", "mission", {"room_id": "r1", "mission_id": "m1", "workspace_id": "w1"})), 1):
        sent = body(node_id, scope, n, **context)
        env = normalize_envelope(sent, AGENT, f"2026-11-12T10:00:0{n}+00:00")
        env["entity_type"], env["lineage_seq"] = "lineage", n
        live.record_event("lineage", node_id, "node.upsert", sent["payload"], envelope=env, feed=False,
                          publish=False, require_durable=True)
        service._apply_lineage(node_id, "node.upsert", sent["payload"], env)
    rebuilt = ControlPlaneRepo()
    load_into(rebuilt, PostgresSource(conn, run=run, use_checkpoints=False))
    assert rebuilt.graph.snapshot() == live.graph.snapshot()
    member = {"kind": "member", "id": "user:alice", "authenticated_by": "collab",
              "access": {"rooms": frozenset({"r1"}), "room_ws": frozenset({("r1", "w1")})}}
    for repo in (live, rebuilt):
        for node_id in ("mission:m1", "task:a", "task:b"):
            assert repo.graph.get_node(OP, node_id)["node"]["id"] == node_id
            with pytest.raises(KeyError):
                repo.graph.get_node(member, node_id)


def test_server_key_scopes_hold_rooms_only():
    repo = ControlPlaneRepo()
    server = ControlPlaneServer(repo, lineage_key_scopes={"k": {"rooms": ["r1"], "missions": ["m1"]}})
    assert [set(v) for v in server.ingest.key_scopes.values()] == [{"rooms"}]
    server._external_lineage(body(scope="room", room_id=ROOM, mission_id="m1"), COLLAB)
    assert server.ingest.key_scopes[COLLAB["id"]] == {"rooms": frozenset({ROOM})}
    with pytest.raises(ValueError, match="retired"):
        server._external_lineage(body("task:z", "mission", 2, room_id=ROOM, mission_id="m1"), COLLAB)


@pytest.mark.parametrize("node_writer,remover,allowed", [
    ("key:owner", "key:op", True), ("key:owner", "key:owner", True), ("key:other", "key:owner", False)],
    ids=["operator", "owner-of-both", "edge-owner-only"])
def test_a_stored_edge_to_a_retired_node_can_still_be_removed(node_writer, remover, allowed):
    repo = ControlPlaneRepo()
    edge = {"edge_type": "dependency", "from_id": "task:a", "to_id": "mission:m1"}
    stored = [("node.upsert", {"node_type": "task", "node_id": "task:a", "label": "l"}, "key:owner"),
              ("node.upsert", {"node_type": "mission", "node_id": "mission:m1", "label": "l"}, node_writer),
              ("edge.add", edge, "key:owner")]
    events = {}
    for n, (event_type, payload, writer) in enumerate(stored, 1):
        events[f"lineage|old-{n}"] = [{
            "event_id": f"old-{n}", "entity_type": "lineage", "entity_id": f"old-{n}", "sequence": 1, "source": "old",
            "source_sequence": n, "event_type": event_type, "payload": {**payload, "_envelope": {"lineage_seq": n}},
            "visibility_scope": "org", "actor": {"kind": "agent", "id": writer, "authenticated_by": "api_key"},
            "ingest_timestamp": f"2026-11-01T10:00:0{n}+00:00"}]
    repo.import_state({"events": events})
    operator = {"kind": "operator", "id": "key:op", "authenticated_by": "api_key"}
    who = operator if remover == "key:op" else {"kind": "agent", "id": remover, "authenticated_by": "api_key"}
    ingest = IngestService(repo, key_scopes=_AnyRoom())
    removal = body(event_type="edge.remove", payload={**edge, "reason": "gone"})

    def removed():
        return repo.graph.get_edge(operator, "dependency", "task:a", "mission:m1")["edges"][0]["removed"]
    assert removed() is False
    if allowed:
        ingest.ingest(removal, who)
    else:
        with pytest.raises(PermissionError):
            ingest.ingest(removal, who)
    assert removed() is allowed
