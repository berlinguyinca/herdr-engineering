"""Activity and event history show only approved entity types; everything else stays stored but is not shown."""
import ast
import asyncio
import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.ingest import INGEST_ENTITY_TYPES
from herdr_engineering.control_plane.projection_history import (
    PRIVATE_FEED_STREAMS,
    PRIVATE_TYPES,
    PUBLIC_TYPES,
    PostgresHistory,
)
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.e2e.pg import ThrowawayPostgres, find_bins

asyncpg = pytest.importorskip("asyncpg")
PACKAGE = Path(__file__).parents[2] / "herdr_engineering"
VISIBLE = ("pr_gate", "pr_gate_notice", "pr_gate_author", "pr_gate_main", "review_job",
           "architecture_snapshot", "architecture_job", "architecture_link", "session", "note")
HIDDEN = ("mission", "mission_activity", "mission_activity_store", "Mission", "never_approved", "review_request", "collab", "team")


def fill(repo):
    """Older visible events first, so hidden ones sit on top of a short page."""
    for kind in VISIBLE:
        repo.record_event(kind, f"{kind}-1", "Shown", {"text": "shown"})
    for kind in HIDDEN:
        repo.record_event(kind, f"{kind}-1", "MissionCreated", {"title": "hidden-title"})


def get(port, path):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"X-API-Key": "reader"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.load(error)


@pytest.fixture
def port():
    repo = ControlPlaneRepo()
    fill(repo)
    server = ControlPlaneServer(repo, host="127.0.0.1", port=0, api_keys={"reader": "viewer"})
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()
    yield server.port
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    bins = find_bins({})
    if bins is None:
        pytest.skip("PostgreSQL server binaries are required")
    db = ThrowawayPostgres(bins, tmp_path_factory.mktemp("types-pg")).start()
    try:
        yield db
    finally:
        db.close()


def test_the_feed_fills_its_page_with_approved_types_only(port):
    status, body = get(port, f"/api/v1/activity?limit={len(VISIBLE)}")
    assert status == 200 and [e["entity_type"] for e in body["events"]] == list(reversed(VISIBLE))


@pytest.mark.parametrize("page", ["", "&limit=10"])
def test_event_history_answers_not_found_for_types_that_are_not_approved(port, page):
    for kind in HIDDEN:
        assert get(port, f"/api/v1/events?entity_type={kind}&entity_id={kind}-1{page}") == (404, {"error": "not found"}), kind
    for kind in VISIBLE:
        status, body = get(port, f"/api/v1/events?entity_type={kind}&entity_id={kind}-1{page}")
        assert status == 200 and [e["event_type"] for e in body["events"]] == ["Shown"], kind


def test_the_stored_feed_hides_old_rows_without_deleting_them(pg):
    loop = asyncio.new_event_loop()
    conn = loop.run_until_complete(asyncpg.connect(pg.dsn))
    history = PostgresHistory(pg.dsn, loop.run_until_complete)
    try:
        fill(ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=loop.run_until_complete)))
        shown = history.recent_events(len(VISIBLE))
        assert [e["entity_type"] for e in shown] == list(reversed(VISIBLE))
        stored = {r["entity_type"] for r in pg.query("SELECT DISTINCT entity_type FROM fabric_events")}
        assert stored >= {"mission", "mission_activity", "mission_activity_store"}
    finally:
        history.close()
        loop.run_until_complete(conn.close())
        loop.close()


# record_event calls that pass on a type chosen by their caller, by file: ingest checks it against INGEST_ENTITY_TYPES.
FORWARDED = {"ingest.py": 2}
# Files that add rows to the journal with their own SQL, and the types they write.
SQL_WRITERS = {"work_graph_store.py": {"team"}}
# Room rows: a feed shared by all readers must not show them. The team routes check who may read them.
ROOM_TYPES = {"team"}


def string_constants(tree):
    return {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            and isinstance(n.value.value, str) for t in n.targets if isinstance(t, ast.Name)}


def imported_constants(tree, by_module):
    return {a.asname or a.name: by_module[n.module.rsplit(".", 1)[-1]][a.name]
            for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module for a in n.names
            if a.name in by_module.get(n.module.rsplit(".", 1)[-1], {})}


def recorded_types():
    """The entity type of every record_event call (literal, own or imported constant), and a count of the others by file."""
    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in PACKAGE.rglob("*.py")}
    by_module = {}
    for path, tree in trees.items():
        by_module.setdefault(path.stem, {}).update(string_constants(tree))
    found, unresolved = {}, {}
    for path, tree in trees.items():
        names = {**imported_constants(tree, by_module), **string_constants(tree)}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "record_event"
                    and len(call.args) >= 3):
                continue
            kind = call.args[0]
            value = kind.value if isinstance(kind, ast.Constant) else names.get(getattr(kind, "id", None))
            if isinstance(value, str):
                found.setdefault(value, f"{path.name}:{call.lineno}")
            else:
                unresolved[path.name] = unresolved.get(path.name, 0) + 1
    return found, unresolved


def test_every_type_the_control_plane_writes_is_either_approved_or_private():
    recorded, unresolved = recorded_types()
    assert unresolved == FORWARDED, "a record_event type this scan cannot read: use a constant, or list it in FORWARDED"
    in_sql = {path.name for path in PACKAGE.rglob("*.py")
              if re.search(r"INSERT INTO fabric_events[ (]", path.read_text(encoding="utf-8"))}
    assert in_sql == set(SQL_WRITERS), "list the types this file writes in SQL_WRITERS"
    writers = {**dict.fromkeys(INGEST_ENTITY_TYPES, "ingest"), **recorded,
               **{kind: name for name, kinds in SQL_WRITERS.items() for kind in kinds}}
    assert {"pr_gate", "architecture_job", "session", "deployment_alert", "deployment_action"} <= set(writers)
    private = PRIVATE_TYPES | PRIVATE_FEED_STREAMS | ROOM_TYPES | {"collab"}
    assert not PUBLIC_TYPES & private
    undecided = {kind: where for kind, where in writers.items() if kind not in PUBLIC_TYPES | private}
    assert not undecided, f"add these to PUBLIC_TYPES or to the private types: {undecided}"
    assert not PUBLIC_TYPES - set(writers), "nothing writes these types: remove them from PUBLIC_TYPES"
