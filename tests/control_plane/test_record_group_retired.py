"""Delivery, usage and handoff records carry no mission identity; old data still loads and totals do not move.

Real Postgres, no mocks. Senders in the field still put ``mission_id`` on payloads and envelopes.
"""

import json
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.envelope import EnvelopeConflict
from herdr_engineering.control_plane.handoff_lineage import row_from_node
from herdr_engineering.control_plane.handoffs import HandoffRegistry
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.retention import sweep_history, sweep_token_usage
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_projection_checkpoint_e2e import DSN, durable  # noqa: F401
from tests.control_plane.test_projection_incremental_recovery import FULL, assert_equivalent, put

database = private_database

PRINCIPAL = {"kind": "agent", "id": "key:pi", "authenticated_by": "api_key"}
DAY = 86400
NOW = datetime(2026, 10, 23, 12, tzinfo=UTC).timestamp()

DELIVERY = [
    ("test_run", "t1", "test_run.completed", {"status": "passed", "passed": 3}),
    ("build", "b1", "build.completed", {"status": "passed"}),
    ("review", "r1", "review.started", {"reviewer": "codex"}),
    ("review_finding", "r1", "review_finding.added", {"severity": "high", "summary": "s"}),
    ("pull_request", "p1", "pull_request.merged", {"status": "merged", "number": 7}),
    ("token_usage", "u1", "token_usage.recorded", {"request_id": "u1", "input_tokens": 5, "model": "m"}),
    ("resource_usage", "c1", "resource_usage.recorded", {"kind": "cpu", "value": 2}),
]


def records(repo):
    delivery = repo.export_state()["delivery"]
    return [*delivery["test_runs"].values(), *delivery["reviews"].values(), *delivery["pull_requests"].values(),
            *delivery["token_usage"].values(), *(r for rows in delivery["resource_usage"].values() for r in rows)]


def assert_no_group_identity(value):
    assert "mission" not in json.dumps(value, default=str)


def stored(run, conn):
    return [dict(r) for r in run(conn.fetch("SELECT * FROM fabric_events"))]


# Every one of these used to be stored under a namespaced key, and the last three used to be refused.
@pytest.mark.parametrize("sent", ["old-group", "pi:old-group", "herdr:old-group", 5, "pi:a:b"])
def test_a_v1_sender_is_accepted_and_nothing_keeps_the_identity(database, sent):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    service = IngestService(repo)
    for kind, identity, event_type, payload in DELIVERY:
        service.ingest({"entity_type": kind, "entity_id": identity, "event_type": event_type, "source": "pi",
                        "payload": {**payload, "mission_id": sent}})
    assert len(records(repo)) == 6
    assert_no_group_identity(records(repo))
    rows = stored(run, conn)
    assert rows and all(r["mission_id"] is None for r in rows)
    assert all("mission" not in str(r["payload"]) for r in rows)
    assert repo.usage_analytics()["tokens"]["total"]["input_tokens"] == 5
    assert repo.usage_analytics()["resources"]["cpu"]["total"] == 2


def test_a_v2_sender_is_stored_without_the_identity_and_redelivery_stays_a_duplicate(database):
    sink, conn, run = database
    service = IngestService(ControlPlaneRepo(sink=sink))
    bodies = [{"schema_version": 2, "event_id": f"e-{n}", "source": "pi", "source_sequence": n,
               "entity_type": kind, "entity_id": identity, "event_type": event_type, "mission_id": "herdr:other",
               "occurred_at": "2026-11-12T10:00:00Z", "payload": {**payload, "mission_id": "herdr:other"}}
              for n, (kind, identity, event_type, payload) in enumerate(DELIVERY)]
    for body in bodies:
        assert service.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is False
    assert_no_group_identity(records(service.repo))
    rows = stored(run, conn)
    assert rows and all(r["mission_id"] is None for r in rows)
    assert all("mission" not in str(r["payload"]) for r in rows)
    # A fresh process has only the durable receipts, whose digests still cover what the sender sent.
    restarted = IngestService(ControlPlaneRepo(sink=sink))
    for body in bodies:
        assert service.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is True
        assert restarted.ingest(body, PRINCIPAL)["envelope"]["duplicate"] is True
    # The fresh process does not know review r1: a stored finding is a duplicate, changed content a conflict, a new one refused.
    finding = next(b for b in bodies if b["entity_type"] == "review_finding")
    again = IngestService(ControlPlaneRepo(sink=sink))
    with pytest.raises(EnvelopeConflict):
        again.ingest({**finding, "payload": {"severity": "low", "summary": "other"}}, PRINCIPAL)
    with pytest.raises(KeyError):
        again.ingest({**finding, "event_id": "e-new", "source_sequence": 99}, PRINCIPAL)
    assert len(stored(run, conn)) == len(rows)
    changed = {**bodies[0], "payload": {**bodies[0]["payload"], "mission_id": "different"}}
    with pytest.raises(EnvelopeConflict):
        service.ingest(changed, PRINCIPAL)


def test_the_repository_takes_no_group_identity():
    repo = ControlPlaneRepo()
    for call in (lambda: repo.upsert_test_run("t", mission_id="m"), lambda: repo.upsert_review("r", mission_id="m"),
                 lambda: repo.upsert_pull_request("p", mission_id="m"), lambda: repo.usage_analytics(mission_id="m"),
                 lambda: repo.list_test_runs(mission_id="m"), lambda: repo.list_reviews(mission_id="m"),
                 lambda: repo.list_pull_requests(mission_id="m"),
                 lambda: repo.record_event("session", "s", "SessionUpdated", {}, mission_id="m")):
        with pytest.raises(TypeError):
            call()
    repo.record_token_usage_row({"project": "p", "request_id": "r", "mission_id": "m"})
    repo.add_resource_usage({"mission_id": "m", "kind": "cpu", "value": 1})
    assert_no_group_identity(repo.export_state())


# Three former groups, two resource kinds, one request id reported twice.
TOKENS = [("u1", "pi:a", 3), ("u2", "pi:b", 4), ("u3", None, 5), ("u1", "pi:a", 3)]
RESOURCES = [("pi:a", "cpu", 1.5), ("pi:b", "cpu", 2.0), (None, "cpu", 4.0), ("pi:a", "gpu", 8.0)]
OLD_TOTALS = {"tokens": 12, "resources": {"cpu": (3, 7.5), "gpu": (1, 8.0)}}


def totals(repo):
    usage = repo.usage_analytics()
    return {"tokens": usage["tokens"]["total"]["input_tokens"],
            "resources": {kind: (b["count"], b["total"]) for kind, b in usage["resources"].items()}}


def write_old_journal(run, conn):
    """Rows as the previous release wrote them: the identity on the column and in the payload."""
    def row(n, kind, identity, event_type, payload, group, session=None):
        run(conn.execute(
            "INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,mission_id,session_id,"
            "payload,source_timestamp,ingest_timestamp) VALUES($1,$2,$3,$4,$5,$6,$7,$8,now(),now())",
            f"old-{n}", n, event_type, kind, identity, group, session,
            json.dumps({**payload, "mission_id": group})))

    n = 0
    for request, group, tokens in TOKENS:
        n += 1
        row(n, "token_usage", f"p{n}", "token_usage.recorded", {"request_id": request, "input_tokens": tokens}, group)
    for group, kind, value in RESOURCES:
        n += 1
        row(n, "resource_usage", f"c{n}", "resource_usage.recorded", {"kind": kind, "value": value}, group)
    row(20, "test_run", "t1", "TestRunStarted", {"kind": "test", "status": "passed"}, "pi:a")
    row(21, "review", "r1", "ReviewStarted", {"reviewer": "codex"}, "pi:a")
    row(22, "pull_request", "p1", "PullRequestOpened", {"status": "open", "number": 1}, "pi:b")
    row(23, "handoff", "h1", "HandoffQueued",
        {"handoff_id": "h1", "state": "queued", "goal": "g", "source": {"session_id": "s1"}, "target": {},
         "created_at": "2026-11-12T10:00:00+00:00"}, "pi:a")


def test_an_old_journal_restores_without_the_identity_and_totals_do_not_move(database):
    sink, conn, run = database
    write_old_journal(run, conn)
    before = stored(run, conn)
    repo = ControlPlaneRepo()
    load_into(repo, PostgresSource(conn, run=run, use_checkpoints=False))
    assert totals(repo) == OLD_TOTALS
    assert len(records(repo)) == 3 + 3 + len(RESOURCES)
    assert_no_group_identity(records(repo))
    assert_no_group_identity(HandoffRegistry(repo).list())
    assert HandoffRegistry(repo).get("h1")["goal"] == "g"
    assert stored(run, conn) == before                     # no row is deleted or rewritten


def old_export():
    source = ControlPlaneRepo()
    source.upsert_test_run("t1", status="passed")
    source.upsert_review("r1", reviewer="codex")
    source.upsert_pull_request("p1", status="open", number=1)
    source.upsert_pull_request("p2", status="open", number=2)
    for request, _, tokens in TOKENS:
        source.add_token_usage({"request_id": request, "input_tokens": tokens})
    state = source.export_state()
    delivery = state["delivery"]
    for name in ("test_runs", "reviews", "token_usage"):
        for rec in delivery[name].values():
            rec["mission_id"] = "pi:a"
    delivery["pull_requests"]["p1"]["mission_id"] = "pi:b"
    delivery["resource_usage"] = {}
    for group, kind, value in RESOURCES:
        delivery["resource_usage"].setdefault(json.dumps([group, kind]), []).append(
            {"mission_id": group, "kind": kind, "value": value, "session_id": None, "unit": None, "payload": None,
             "occurred_at": "2026-11-12T10:00:00+00:00"})
    for stream in state["events"].values():
        for event in stream:
            event["mission_id"] = "pi:a"
    return state


def test_an_old_export_is_imported_without_the_identity_and_totals_do_not_move():
    state = old_export()
    before = json.dumps(state["delivery"], sort_keys=True)
    repo = ControlPlaneRepo()
    repo.import_state(state)
    assert totals(repo) == OLD_TOTALS
    assert_no_group_identity(records(repo))
    assert all("mission_id" not in event for stream in repo.export_state()["events"].values() for event in stream)
    assert json.dumps(state["delivery"], sort_keys=True) == before          # the caller's export is not edited
    # Only records that carry the field are copied; the others are adopted.
    assert repo._pull_requests["p2"] is state["delivery"]["pull_requests"]["p2"]
    assert repo._pull_requests["p1"] is not state["delivery"]["pull_requests"]["p1"]
    again = ControlPlaneRepo()
    again.import_state(repo.export_state())
    assert totals(again) == OLD_TOTALS


def test_retention_sweeps_the_same_resource_records_by_age(database):
    sink, conn, run = database
    clock = [NOW - 40 * DAY]
    repo = ControlPlaneRepo(now=lambda: clock[0], sink=sink)
    service = IngestService(repo)

    def report(group, value):
        stamp = datetime.fromtimestamp(clock[0], UTC).isoformat()
        service.ingest({"entity_type": "resource_usage", "entity_id": f"c{value}", "source": "pi",
                        "event_type": "resource_usage.recorded",
                        "payload": {"mission_id": group, "kind": "cpu", "value": value, "occurred_at": stamp}})

    for group, value in (("a", 1), ("b", 2), (None, 4)):
        report(group, value)
    clock[0] = NOW - DAY
    for group, value in (("a", 8), ("b", 16), (None, 32)):
        report(group, value)
    clock[0] = NOW
    assert repo.usage_analytics()["resources"]["cpu"]["total"] == 63
    sweep_history(repo)
    assert repo.usage_analytics()["resources"]["cpu"] == {"count": 3, "total": 56.0, "unit": None}
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='resource_usage'")) == 3


def test_hourly_rows_stored_with_the_old_dimension_are_summed_exactly_once(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    sink = DurableEventSink(conn=conn, run=run, dsn=f"postgresql://t@/postgres?host={socket}")
    clock = [NOW - 12 * DAY]
    repo = ControlPlaneRepo(now=lambda: clock[0], sink=sink)
    bucket = datetime.fromtimestamp(clock[0], UTC).replace(minute=0, second=0, microsecond=0)
    for group, tokens in (("pi:a", 100), ("pi:b", 20), (None, 3)):
        dimensions = {"project": "p", "model": "m", "mission_id": group, "session_id": None,
                      "source": "llm-proxy", "usage_known": False, "error_class": None}
        run(conn.execute(
            "INSERT INTO llm_usage_hourly(bucket,dimension_key,dimensions,requests,failed,input_tokens,"
            "output_tokens,reasoning_tokens,cache_read_tokens,cache_write_tokens) "
            "VALUES($1,sha256(convert_to($2::jsonb::text,'UTF8')),$2::jsonb,1,0,$3,0,0,0,0)",
            bucket, json.dumps(dimensions), tokens))
    repo.record_token_usage("p", "m", 5000, request_id="new")
    clock[0] = NOW
    for _ in range(3):
        total = repo.token_analytics()["total"]
        assert (total["requests"], total["input_tokens"]) == (4, 5123)
        assert repo.usage_analytics()["tokens"]["total"]["input_tokens"] == 5123
        assert_no_group_identity(sink.hourly_usage.read())
        sweep_token_usage(repo, raw_retention_days=4)
    assert run(conn.fetchval("SELECT count(*) FROM llm_usage_hourly")) == 4


@pytest.mark.skipif(not DSN, reason="dedicated HERDR_PERF_PG_DSN required")
def test_checkpoint_restore_over_old_rows_equals_a_full_replay(durable):  # noqa: F811
    conn, run, recover = durable

    async def old(n, kind, identity, event_type, payload):
        await conn.execute(
            "INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,mission_id,payload,"
            "source_timestamp,ingest_timestamp) VALUES($1,$2,$3,$4,$5,'pi:a',$6,"
            "'2026-01-01'::timestamptz + make_interval(mins => $7::int), '2026-01-01'::timestamptz + make_interval(mins => $7::int))",
            f"old-{n}", n, event_type, kind, identity, json.dumps({**payload, "mission_id": "pi:a"}), n)

    run(conn.execute("INSERT INTO missions(mission_id,title) VALUES ('pi:a','old')"))
    run(put(conn, "svc", 0, "service", "svc-one", "ServiceRegistered",
            {"service_name": "App", "host_id": "h", "port": 80, "status": "healthy"}, minute=0))
    run(old(1, "token_usage", "u1", "token_usage.recorded", {"request_id": "u1", "input_tokens": 3}))
    run(old(2, "resource_usage", "c2", "resource_usage.recorded", {"kind": "cpu", "value": 1}))
    run(old(3, "pull_request", "p1", "PullRequestOpened", {"status": "open", "number": 1}))
    recover(publish=True)
    run(old(4, "resource_usage", "c4", "resource_usage.recorded", {"kind": "cpu", "value": 2}))
    run(old(5, "token_usage", "u2", "token_usage.recorded", {"request_id": "u2", "input_tokens": 4}))

    incremental, source = assert_equivalent(recover, None)
    assert source.recovery_info["tail_events"] > 0
    for repo in (incremental, recover(budgets=FULL)[0]):
        assert totals(repo) == {"tokens": 7, "resources": {"cpu": (2, 3.0)}}
        assert len(records(repo)) == 5
        assert_no_group_identity(records(repo))


def test_a_handoff_drops_the_identity_and_redelivery_stays_a_duplicate():
    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    body = {"handoff_id": "h1", "source_harness": "pi", "target_harness": "claude", "goal": "g",
            "mission_id": "pi:a", "room_id": "room"}
    row, duplicate = registry.create(body, PRINCIPAL)
    assert duplicate is False and row["room_id"] == "room"
    assert registry.create(body, PRINCIPAL)[1] is True
    registry.transition("h1", "claimed", PRINCIPAL)
    assert_no_group_identity([registry.list(), HandoffRegistry(repo).list(), repo.export_state()["events"]])


def test_a_lineage_handoff_row_has_no_identity():
    node = {"node_type": "handoff", "id": "h1", "attrs": {"mission_id": "m9"}}
    assert_no_group_identity(row_from_node(node))
