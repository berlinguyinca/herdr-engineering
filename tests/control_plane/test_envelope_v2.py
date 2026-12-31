"""Event envelope v2 (docs/contracts/event-envelope-v2.md): server rules."""
import asyncio
import json
import threading
import urllib.error
import urllib.request

import pytest

from herdr_engineering.control_plane import events
from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.envelope import EnvelopeConflict
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db

PRINCIPAL = {"kind": "agent", "id": "key:abc", "authenticated_by": "api_key"}


def body(seq=0, event_id=None, **extra):
    return {"schema_version": 2, "event_id": event_id or f"ev-{seq}",
            "source": "pi", "source_sequence": seq,
            "entity_type": "task", "entity_id": "t1", "event_type": "task.note",
            "occurred_at": "2026-10-22T10:00:00Z", "payload": {"n": seq}, **extra}


def svc(repo=None):
    repo = repo or ControlPlaneRepo()
    return repo, IngestService(repo)


def stored(repo):
    return repo.stream("task", "t1")


# ------------------------------------------------------------ idempotency
def test_duplicate_is_acknowledged_not_reapplied():
    repo, s = svc()
    first = s.ingest(body(0), PRINCIPAL)
    again = s.ingest(body(0), PRINCIPAL)
    assert first["envelope"]["duplicate"] is False
    assert again["envelope"]["duplicate"] is True
    assert len(stored(repo)) == 1


def test_same_event_id_different_content_conflicts_and_keeps_original():
    repo, s = svc()
    s.ingest(body(0), PRINCIPAL)
    changed = body(0)
    changed["payload"] = {"n": 999}
    with pytest.raises(EnvelopeConflict):
        s.ingest(changed, PRINCIPAL)
    assert [e["payload"]["n"] for e in stored(repo)] == [0]


def test_source_sequence_collision_with_other_event_id():
    repo, s = svc()
    s.ingest(body(3, event_id="a"), PRINCIPAL)
    with pytest.raises(EnvelopeConflict):
        s.ingest(body(3, event_id="b"), PRINCIPAL)
    assert len(stored(repo)) == 1


# -------------------------------------------------------------- gaps
def test_gap_opens_on_jump_and_closes_on_out_of_order_arrival():
    repo, s = svc()
    s.ingest(body(0), PRINCIPAL)
    s.ingest(body(3), PRINCIPAL)
    state = repo.ledger.source_state("pi")
    assert state["last_sequence"] == 3
    assert [(g["from"], g["to"]) for g in state["gaps"]] == [(1, 2)]
    s.ingest(body(2), PRINCIPAL)  # late arrival inside the gap
    assert [(g["from"], g["to"]) for g in repo.ledger.source_state("pi")["gaps"]] == [(1, 1)]
    s.ingest(body(1), PRINCIPAL)
    state = repo.ledger.source_state("pi")
    assert state["gaps"] == [] and state["last_sequence"] == 3


def test_late_arrival_splitting_a_gap_keeps_the_ledger_restorable():
    from herdr_engineering.control_plane import envelope
    repo, s = svc()
    for i in range(0, 64 * 10 + 1, 10):  # 64 wide gaps: exactly at the cap
        s.ingest(body(i), PRINCIPAL)
    assert len(repo.ledger.source_state("pi")["gaps"]) == envelope.MAX_GAPS_PER_SOURCE
    s.ingest(body(75), PRINCIPAL)  # lands mid-gap: closing it splits one gap into two
    state = repo.ledger.source_state("pi")
    assert len(state["gaps"]) <= envelope.MAX_GAPS_PER_SOURCE and state["gaps_truncated"] is True
    # the exported checkpoint must restore (restore rejects a source over the cap)
    envelope.SourceLedger().restore_checkpoint(repo.ledger.export_checkpoint())


def test_freshness_is_stale_without_events_and_healthy_after_one():
    clock = [1_000_000.0]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    s = IngestService(repo)
    assert repo.ledger.source_state("pi")["status"] == "stale"
    s.ingest(body(0), PRINCIPAL)
    assert repo.ledger.source_state("pi")["status"] == "healthy"
    clock[0] += repo.ledger.freshness_seconds + 1
    assert repo.ledger.source_state("pi")["status"] == "stale"


# ------------------------------------------------------------ normalisation
def test_client_supplied_actor_is_ignored_and_kept_as_claim_only():
    repo, s = svc()
    s.ingest(body(0, actor={"kind": "operator", "id": "root", "authenticated_by": "me"}), PRINCIPAL)
    ev = stored(repo)[0]
    assert ev["actor"] == PRINCIPAL
    assert ev["payload"]["_envelope"]["claimed_actor"]["id"] == "root"


def test_received_at_overwritten_and_occurred_at_stored_as_source_timestamp():
    repo, s = svc()
    s.ingest(body(0, received_at="1999-01-01T00:00:00Z"), PRINCIPAL)
    ev = stored(repo)[0]
    assert ev["source_timestamp"] == "2026-10-22T10:00:00+00:00"
    assert not ev["ingest_timestamp"].startswith("1999")


def test_visibility_defaults_and_unknown_fall_back_to_private():
    repo, s = svc()
    s.ingest(body(0), PRINCIPAL)
    s.ingest(body(1, visibility_scope="galaxy"), PRINCIPAL)
    s.ingest(body(2, visibility_scope="room"), PRINCIPAL)
    assert [e["visibility_scope"] for e in stored(repo)] == ["private", "private", "room"]


def test_schema_version_3_is_rejected():
    _, s = svc()
    with pytest.raises(ValueError, match="schema_version"):
        s.ingest({**body(0), "schema_version": 3}, PRINCIPAL)


@pytest.mark.parametrize("drop", ["event_id", "source", "source_sequence"])
def test_v2_requires_identity_fields(drop):
    _, s = svc()
    b = body(0)
    del b[drop]
    with pytest.raises(ValueError):
        s.ingest(b, PRINCIPAL)


def test_v1_body_is_unchanged():
    repo, s = svc()
    s.ingest({"entity_type": "task", "entity_id": "t1", "event_type": "task.note",
              "source_sequence": 7, "payload": {"x": 1}}, PRINCIPAL)
    ev = stored(repo)[0]
    assert ev["schema_version"] == 1 and "source" not in ev and "actor" not in ev
    assert repo.ledger.source_states() == []


def test_typed_entity_carries_envelope_on_its_event():
    repo, s = svc()
    s.ingest({"schema_version": 2, "event_id": "h1", "source": "herdr", "source_sequence": 0,
              "entity_type": "host", "entity_id": "bender", "event_type": "host.registered",
              "payload": {"host_name": "bender"}}, PRINCIPAL)
    ev = repo.stream("host", "bender")[0]
    assert ev["event_id"] == "h1" and ev["actor"] == PRINCIPAL
    assert len(repo.list_hosts()) == 1


# ------------------------------------------------------------ durability
def _actor_dom(r):
    actor = r.get("actor")
    actor = json.loads(actor) if isinstance(actor, str) else (actor or {})
    return actor.get("id") or ""


class V2Conn:
    """Fake asyncpg conn honouring the unique indexes and the v2 INSERT."""

    def __init__(self):
        self.rows, self.fail = [], None
        self.pre0005 = False          # True: event_id is still one global primary key

    async def fetch(self, sql, *a):
        if "WHERE event_id" in sql:
            return [{"source": r.get("source"), "source_sequence": r.get("source_sequence")}
                    for r in self.rows if r["event_id"] == a[0] and (len(a) < 2 or _actor_dom(r) == a[1])]
        if "ORDER BY sequence" in sql:
            return [r for r in self.rows if (r["entity_type"], r["entity_id"]) == (a[0], a[1])]
        return []

    async def execute(self, sql, *a):
        return None

    async def fetchrow(self, sql, *a):
        if self.fail:
            raise self.fail
        cols = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
        row = dict(zip(cols, a))
        # migration 0005: event_id unique per actor; 0004: (actor, source, seq) unique.
        # Bare ON CONFLICT DO NOTHING absorbs BOTH violations and returns no row.
        if any(r["event_id"] == row["event_id"] and (self.pre0005 or _actor_dom(r) == _actor_dom(row))
               for r in self.rows):
            return None
        if row.get("source") is not None and any(
                (_actor_dom(r), r.get("source"), r.get("source_sequence"))
                == (_actor_dom(row), row.get("source"), row.get("source_sequence"))
                for r in self.rows):
            return None
        self.rows.append(row)
        return {"event_id": row["event_id"]}


def test_durable_replay_returns_v2_fields():
    conn = V2Conn()
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    IngestService(repo).ingest(body(0, evidence_refs=[{"kind": "git", "uri": "u", "revision": "abc"}],
                                    task_id="T1", correlation_id="c1"), PRINCIPAL)
    back = asyncio.run(events.EventStore(conn).read_stream("task", "t1"))[0]
    assert back.event_id == "ev-0" and back.schema_version == 2
    assert (back.source, back.source_sequence, back.task_id, back.correlation_id) == ("pi", 0, "T1", "c1")
    assert back.actor == PRINCIPAL and back.visibility_scope == "private"
    assert back.evidence_refs[0]["revision"] == "abc"


def test_durable_failure_fails_ingest_and_leaves_no_ledger_trace():
    conn = V2Conn()
    conn.fail = ConnectionError("db down")
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    s = IngestService(repo)
    with pytest.raises(ConnectionError):
        s.ingest(body(0), PRINCIPAL)
    assert repo.ledger.source_states() == []
    conn.fail = None
    assert s.ingest(body(0), PRINCIPAL)["envelope"]["duplicate"] is False  # retry applies


def test_restart_hydration_restores_ledger_from_replayed_events():
    conn = V2Conn()
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    s = IngestService(repo)
    s.ingest(body(0), PRINCIPAL)
    s.ingest(body(2), PRINCIPAL)
    fresh = ControlPlaneRepo()
    fresh.import_state({"events": {"task|t1": stored(repo)}, "event_order": []})
    assert [(g["from"], g["to"]) for g in fresh.ledger.source_state("pi")["gaps"]] == [(1, 1)]
    again = IngestService(fresh).ingest(body(0), PRINCIPAL)
    assert again["envelope"]["duplicate"] is True
    with pytest.raises(EnvelopeConflict):
        IngestService(fresh).ingest(body(2, event_id="other"), PRINCIPAL)


# ------------------------------------------------------------ EventStore
class RaisingConn:
    def __init__(self, exc):
        self.exc = exc

    async def fetchrow(self, sql, *a):
        raise self.exc


def test_append_failure_is_not_reported_as_duplicate():
    ev = events.make_event("task", "t1", "x")
    with pytest.raises(ConnectionError):
        asyncio.run(events.EventStore(RaisingConn(ConnectionError("down"))).append(ev))


def test_append_unique_violation_on_sequence_raises_collision():
    exc = Exception("dup")
    exc.sqlstate = "23505"
    ev = events.Event(event_id="e", source="pi", source_sequence=1)
    with pytest.raises(events.SequenceCollision):
        asyncio.run(events.EventStore(RaisingConn(exc)).append(ev))


def test_sink_record_required_propagates_but_record_stays_best_effort():
    sink = DurableEventSink(conn=RaisingConn(ConnectionError("down")), run=asyncio.run)
    ev = {"event_id": "e1", "entity_type": "a", "entity_id": "b", "event_type": "c"}
    sink.record(ev)  # never raises
    with pytest.raises(ConnectionError):
        sink.record_required(ev)


# --------------------------------------------------------------- HTTP
@pytest.fixture()
def http():
    repo = ControlPlaneRepo()
    svr = ControlPlaneServer(repo, api_keys={"op-1": "operator", "ing-1": "ingest"})
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    yield f"http://127.0.0.1:{svr.port}", repo
    svr.shutdown()


def _post(base, payload, key="ing-1"):
    req = urllib.request.Request(
        base + "/api/v1/ingest", data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_http_actor_comes_from_key_and_conflicts_are_409(http):
    base, repo = http
    status, out = _post(base, body(0, actor={"kind": "operator", "id": "root"}))
    assert status == 200 and out["entity"]["envelope"]["duplicate"] is False
    ev = repo.stream("task", "t1")[0]
    assert ev["actor"]["kind"] == "ingest" and ev["actor"]["id"].startswith("key:")
    assert "ing-1" not in json.dumps(ev)
    assert _post(base, body(0))[0] == 200
    assert _post(base, {**body(0), "payload": {"n": 5}})[0] == 409
    assert _post(base, body(0, event_id="other"))[0] == 409
    assert _post(base, {**body(1), "schema_version": 3})[0] == 400
    req = urllib.request.Request(base + "/api/v1/ingest/sources", headers={"X-API-Key": "ing-1"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read())["sources"][0]["source"] == "pi"


# ------------------------------------------------- review fixes (round 2)
def durable():
    conn = V2Conn()
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    return conn, repo, IngestService(repo)


def test_lost_ack_retry_is_a_duplicate_not_a_503(database):
    sink, conn, run = database
    IngestService(ControlPlaneRepo(sink=sink)).ingest(body(0), PRINCIPAL)
    fresh_repo = ControlPlaneRepo(sink=sink)
    again = IngestService(fresh_repo).ingest(body(0), PRINCIPAL)
    assert again["envelope"]["duplicate"] is True
    assert fresh_repo.ledger.source_state("pi")["last_sequence"] == 0
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events")) == 1


def test_lost_ack_with_different_sequence_is_a_conflict(database):
    sink, _, _ = database
    IngestService(ControlPlaneRepo(sink=sink)).ingest(body(0), PRINCIPAL)
    fresh = IngestService(ControlPlaneRepo(sink=sink))
    with pytest.raises(EnvelopeConflict):
        fresh.ingest(body(5, event_id="ev-0"), PRINCIPAL)


def test_db_sequence_collision_becomes_conflict_without_leaking_other_id():
    conn, repo, s = durable()
    s.ingest(body(0, event_id="secret-other-event"), PRINCIPAL)
    fresh = IngestService(ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run)))
    with pytest.raises(EnvelopeConflict) as err:
        fresh.ingest(body(0, event_id="mine"), PRINCIPAL)
    assert "secret-other-event" not in str(err.value)


def test_failed_durable_write_leaves_no_entity_state():
    conn, repo, s = durable()
    conn.fail = ConnectionError("db down")
    with pytest.raises(ConnectionError):
        s.ingest({"schema_version": 2, "event_id": "h", "source": "pi", "source_sequence": 0,
                  "entity_type": "host", "entity_id": "bender", "event_type": "host.registered",
                  "payload": {"host_name": "bender"}}, PRINCIPAL)
    assert repo.list_hosts() == []


def test_invalid_handler_input_is_rejected_before_anything_is_stored():
    conn, repo, s = durable()
    with pytest.raises(ValueError):
        s.ingest({"schema_version": 2, "event_id": "m", "source": "pi", "source_sequence": 0,
                  "entity_type": "test_run", "entity_id": "t1", "event_type": "test_run.finished",
                  "payload": {"passed": -1}}, PRINCIPAL)
    assert conn.rows == [] and repo.ledger.source_states() == []


def test_inspector_envelope_is_persisted_and_survives_restart():
    conn, repo, s = durable()
    ib = {"schema_version": 2, "event_id": "i0", "source": "pi", "source_sequence": 0,
          "entity_type": "inspector", "entity_id": "s1", "event_type": "inspector.message",
          "payload": {"kind": "message", "role": "user", "text": "private words"}}
    s.ingest(ib, PRINCIPAL)
    s.ingest({**ib, "event_id": "i2", "source_sequence": 2}, PRINCIPAL)
    env_rows = [r for r in conn.rows if r.get("source") == "pi"]
    assert [r["event_id"] for r in env_rows] == ["i0", "i2"]
    assert "private words" not in json.dumps([r["payload"] for r in env_rows])
    fresh = ControlPlaneRepo()
    fresh.import_state({"events": {"inspector|s1": [
        {**r, "payload": json.loads(r["payload"]), "entity_type": "inspector", "entity_id": "s1",
         "ingest_timestamp": f"2026-10-22T10:00:0{i}+00:00", "sequence": i}
        for i, r in enumerate(env_rows)]}, "event_order": []})
    assert IngestService(fresh).ingest(ib, PRINCIPAL)["envelope"]["duplicate"] is True
    with pytest.raises(EnvelopeConflict):
        IngestService(fresh).ingest({**ib, "event_id": "x"}, PRINCIPAL)
    assert [(g["from"], g["to"]) for g in fresh.ledger.source_state("pi")["gaps"]] == [(1, 1)]


def test_hydrated_ledger_still_detects_changed_content_for_same_event_id():
    conn, repo, s = durable()
    s.ingest(body(0), PRINCIPAL)
    fresh = ControlPlaneRepo()
    fresh.import_state({"events": {"task|t1": [
        {**r, "payload": json.loads(r["payload"]), "ingest_timestamp": "2026-10-22T10:00:00+00:00"}
        for r in conn.rows]}, "event_order": []})
    with pytest.raises(EnvelopeConflict):
        IngestService(fresh).ingest({**body(0), "payload": {"n": 42}}, PRINCIPAL)


def test_handler_that_records_two_events_still_has_one_envelope_row():
    repo, s = svc()
    s.ingest({"schema_version": 2, "event_id": "s-ev", "source": "pi", "source_sequence": 0,
              "entity_type": "session", "entity_id": "w1:t1", "event_type": "session.started",
              "payload": {"host_id": "bender", "agent_role": "pi"}}, PRINCIPAL)
    rows = repo.stream("session", "w1:t1")
    assert sum(1 for e in rows if e["event_id"] == "s-ev") == 1
    assert sum(1 for e in rows if e.get("source") == "pi") == 1
    assert all(e["event_type"] != "session.started" or e["event_id"] == "s-ev" for e in rows)
    # envelope-only rows stay out of the global feed
    assert all(e["event_id"] != "s-ev" for e in repo.recent_events(50))


def test_concurrent_same_event_id_has_exactly_one_new():
    repo, s = svc()
    results = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        results.append(s.ingest(body(0), PRINCIPAL)["envelope"]["duplicate"])

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(False) == 1 and results.count(True) == 7
    assert len(stored(repo)) == 1


def test_source_sequence_is_bounded_to_bigint():
    _, s = svc()
    with pytest.raises(ValueError):
        s.ingest(body(2**63), PRINCIPAL)
    assert s.ingest(body(2**63 - 1), PRINCIPAL)["envelope"]["duplicate"] is False


def test_gaps_and_sources_are_bounded():
    repo, s = svc()
    for i in range(0, 400, 2):  # every other sequence => 199 gaps
        s.ingest(body(i), PRINCIPAL)
    state = repo.ledger.source_state("pi")
    assert len(state["gaps"]) <= 64 and state["gaps_truncated"] is True
    from herdr_engineering.control_plane import envelope
    ledger = repo.ledger
    for i in range(envelope.MAX_SOURCES + 5):
        e = {"event_id": f"x{i}", "source": f"s{i}", "source_sequence": 0,
             "content_hash": "h", "received_at": f"2026-10-22T10:{i // 60:02d}:{i % 60:02d}+00:00"}
        ledger.commit(e, persist=False)
    assert len(ledger.source_states()) <= envelope.MAX_SOURCES


def test_http_sequence_collision_is_409_and_storage_errors_are_not_echoed():
    conn = V2Conn()
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    import hashlib  # the same key's earlier event: the sequence domain is (principal, source)
    same_key = {"kind": "ingest", "id": "key:" + hashlib.sha256(b"ing-1").hexdigest()[:12],
                "authenticated_by": "api_key"}
    IngestService(repo).ingest(body(0, event_id="secret-other-event"), same_key)
    repo2 = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    svr = ControlPlaneServer(repo2, api_keys={"ing-1": "ingest"})
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    try:
        base = f"http://127.0.0.1:{svr.port}"
        status, out = _post(base, body(0, event_id="mine"))
        assert status == 409 and "secret-other-event" not in json.dumps(out)
        conn.fail = ConnectionError("dsn postgres://user@internal-host/db")
        status, out = _post(base, body(7, event_id="boom"))
        assert status == 500 and "internal-host" not in json.dumps(out)
    finally:
        svr.shutdown()


OTHER_PRINCIPAL = {"kind": "agent", "id": "key:other", "authenticated_by": "api_key"}


def test_sequence_domain_is_per_principal_and_source():
    repo, s = svc()
    s.ingest(body(5, event_id="attacker-5"), OTHER_PRINCIPAL)         # another key takes pi/5 first
    mine = s.ingest(body(5, event_id="mine-5"), PRINCIPAL)             # not a collision for this key
    assert mine["envelope"]["duplicate"] is False
    with pytest.raises(EnvelopeConflict):                              # a true conflict inside one domain
        s.ingest(body(5, event_id="mine-5b"), PRINCIPAL)
    s.ingest(body(8, event_id="other-8"), OTHER_PRINCIPAL)             # gap opens in the other domain only
    mine_state = repo.ledger.source_state("pi", PRINCIPAL["id"])
    other_state = repo.ledger.source_state("pi", OTHER_PRINCIPAL["id"])
    assert mine_state["gaps"] == [] and mine_state["actor"] == PRINCIPAL["id"]
    assert [(g["from"], g["to"]) for g in other_state["gaps"]] == [(6, 7)]
    listed = repo.ledger.source_states()
    assert {(st["actor"], st["source"]) for st in listed} == {(PRINCIPAL["id"], "pi"), (OTHER_PRINCIPAL["id"], "pi")}
    # an identical retry by the owning key is still a duplicate; by another key it is not a free pass
    assert s.ingest(body(5, event_id="mine-5"), PRINCIPAL)["envelope"]["duplicate"] is True


def test_per_principal_domain_survives_restart_and_durable_unique_index():
    conn, repo, s = durable()
    s.ingest(body(5, event_id="a-5"), OTHER_PRINCIPAL)
    s.ingest(body(5, event_id="m-5"), PRINCIPAL)
    assert len(conn.rows) == 2                                          # both stored under the (actor, source, seq) index
    fresh = ControlPlaneRepo()
    fresh.import_state({"events": {"task|t1": [
        {**r, "payload": json.loads(r["payload"]), "ingest_timestamp": f"2026-10-22T10:00:0{i}+00:00"}
        for i, r in enumerate(conn.rows)]}, "event_order": []})
    assert {(st["actor"], st["source"]) for st in fresh.ledger.source_states()} == {
        (PRINCIPAL["id"], "pi"), (OTHER_PRINCIPAL["id"], "pi")}
    with pytest.raises(EnvelopeConflict):
        IngestService(fresh).ingest(body(5, event_id="m-5b"), PRINCIPAL)
    assert IngestService(fresh).ingest(body(5, event_id="m-5"), PRINCIPAL)["envelope"]["duplicate"] is True


def test_durable_event_id_is_per_principal_and_survives_ledger_loss():
    other = {"kind": "agent", "id": "key:other", "authenticated_by": "api_key"}
    conn = V2Conn()
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    s = IngestService(repo)
    s.ingest(body(0, event_id="shared-id"), other)
    repo.ledger._events.clear()          # ledger evicted / restarted without hydrate
    repo.ledger._sequences.clear()
    ack = s.ingest(body(0, event_id="shared-id"), PRINCIPAL)
    assert ack["envelope"]["duplicate"] is False
    assert sorted(r["event_id"] for r in conn.rows) == ["shared-id", "shared-id"]
    # the owner's own replay after eviction is recognised as a duplicate by (actor, id)
    again = s.ingest(body(0, event_id="shared-id"), PRINCIPAL)
    assert again["envelope"]["duplicate"] is True


def test_cross_principal_event_id_before_migration_0005_says_what_happened():
    other = {"kind": "agent", "id": "key:other", "authenticated_by": "api_key"}
    conn = V2Conn()
    conn.pre0005 = True
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=asyncio.run))
    s = IngestService(repo)
    s.ingest(body(0, event_id="shared-id"), other)
    with pytest.raises(EnvelopeConflict) as ei:
        s.ingest(body(0, event_id="shared-id"), PRINCIPAL)
    assert "event_id" in str(ei.value) and "0005" in str(ei.value) and "another principal" in str(ei.value)
    # a genuine sequence clash keeps its own message
    s.ingest(body(1, event_id="mine"), PRINCIPAL)
    with pytest.raises(EnvelopeConflict) as ei:
        s.ingest(body(1, event_id="other-id"), PRINCIPAL)
    assert "sequence" in str(ei.value) and "0005" not in str(ei.value)
