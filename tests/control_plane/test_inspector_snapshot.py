"""Snapshot + delta must rebuild EXACTLY what a full replay builds, and anything doubtful must be refused."""
import json
import random
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane import inspector as insp
from herdr_engineering.control_plane.inspector import InspectorStore, SnapshotStale

T0 = 1_800_000_000.0
LIMITS = {"max_events_per_session": 25, "max_bytes_per_session": 6000}


def store(**kw):
    return InspectorStore(limits=LIMITS, clock=lambda: T0 + 10_000, **kw)


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


def stream(n=900, seed=7):
    """Deterministic durable rows across several sessions, with reused call ids, tests, usage, lifecycle and prefs."""
    rnd = random.Random(seed)
    rows, rev = [], {}
    sessions = [f"s{i}" for i in range(6)]
    for i in range(n):
        sid, t = rnd.choice(sessions), T0 + i * 3
        rev[sid] = rev.get(sid, 0) + 1
        roll = rnd.random()
        if roll < 0.28:
            kind, body = "message", {"role": rnd.choice(["user", "assistant"]), "text": f"hello {i} token=abcdefgh{i}" * rnd.randint(1, 6)}
        elif roll < 0.55:
            cid = f"c{rnd.randint(0, 9)}"
            kind, body = "tool", {"call_id": cid, "tool": "bash", "phase": rnd.choice(["start", "update", "end"]),
                                  "args_preview": f"ls {i}", "output": "x" * rnd.randint(0, 300)}
        elif roll < 0.65:
            kind, body = "file", {"path": f"/src/f{i % 7}.py", "op": "edit", "diff": "+a\n-b\n" * rnd.randint(1, 5)}
        elif roll < 0.75:
            kind, body = "usage", {"input_tokens": rnd.randint(1, 900), "output_tokens": rnd.randint(1, 90)}
        elif roll < 0.82:
            rid = f"r{rnd.randint(0, 4)}"
            kind, body = "test", {"run_id": rid, "command": "pytest", "phase": rnd.choice(["start", "end"]), "passed": i % 9, "failed": i % 2}
        elif roll < 0.87:
            kind, body = "association", {"mission_id": f"m{i % 3}"}
        elif roll < 0.91:
            kind, body = "model", {"model": f"model-{i % 4}"}
        elif roll < 0.96:
            kind, body = "lifecycle", {"phase": rnd.choice(["started", "restarted", "interrupted", "ended"]), "dropped": rnd.randint(0, 3)}
        else:
            kind, body = "capabilities", {"reasoning": "summary", "usage": True}
        if rnd.random() < 0.3:
            body["event_id"] = f"e{rnd.randint(0, 120)}"          # some duplicates
        rows.append({"event_type": f"inspector.{kind}", "entity_id": sid, "sequence": i + 1,
                     "source_timestamp": iso(t), "ingest_timestamp": iso(t + 0.5),
                     "payload": {**body, "kind": kind, "_received_at": t, "_sequence": rev[sid]}})
    rows.append({"event_type": "inspector.preferences", "entity_id": "s1", "sequence": n + 1, "source_timestamp": iso(T0 + n * 3),
                 "ingest_timestamp": iso(T0 + n * 3), "payload": {"prefs": {"max_events_per_session": 12}, "scope": "session", "_received_at": T0 + n * 3}})
    return rows


def canon(state):
    """last_ingest is the wall-clock moment a replay ran, so it legitimately differs between two replays."""
    for sess in state["sessions"]:
        sess["last_ingest"] = None
    return json.dumps(state, sort_keys=True)


def roundtrip(s):
    return json.loads(json.dumps(s.export_state()))


@pytest.mark.parametrize("cut", [0, 1, 137, 450, 899, 901])
def test_snapshot_plus_delta_equals_full_replay(cut):
    rows = stream()
    full = store()
    full.hydrate(rows)
    head = store()
    head.hydrate(rows[:cut])
    resumed = store()
    resumed.load_state(roundtrip(head))
    resumed.hydrate_delta(rows[cut:])
    assert canon(resumed.export_state()) == canon(full.export_state())
    assert resumed.replay_watermark == full.replay_watermark and resumed.replay_count == full.replay_count


def test_a_snapshot_chain_equals_full_replay():
    rows = stream(600, seed=3)
    full = store()
    full.hydrate(rows)
    cur = store()
    for lo in range(0, len(rows), 97):
        nxt = store()
        nxt.load_state(roundtrip(cur))
        nxt.hydrate_delta(rows[lo:lo + 97])
        cur = nxt
    assert canon(cur.export_state()) == canon(full.export_state())


def test_the_loaded_store_serves_the_same_reads():
    rows = stream(400, seed=5)
    full, head, resumed = store(), store(), store()
    full.hydrate(rows)
    head.hydrate(rows[:200])
    resumed.load_state(roundtrip(head))
    resumed.hydrate_delta(rows[200:])
    assert full.usage_events() == resumed.usage_events()


def test_reasoning_is_never_in_a_snapshot():
    s = store()
    s.hydrate([{"event_type": "inspector.reasoning", "entity_id": "s0", "sequence": 1, "source_timestamp": iso(T0),
                "payload": {"kind": "reasoning", "text": "private chain of thought", "_received_at": T0}}])
    assert "private chain of thought" not in json.dumps(s.export_state())


def test_refuses_another_version_or_other_limits_or_other_redaction_rules(monkeypatch):
    head = store()
    head.hydrate(stream(50))
    blob = roundtrip(head)
    with pytest.raises(SnapshotStale):
        store().load_state({**blob, "version": 999})
    with pytest.raises(SnapshotStale):
        InspectorStore(limits={"max_events_per_session": 26}, clock=lambda: T0 + 10_000).load_state(blob)
    monkeypatch.setattr(insp, "rules_fingerprint", lambda: "a different rule set")
    with pytest.raises(SnapshotStale):
        store().load_state(blob)


def test_refuses_a_delta_that_orders_before_the_snapshot():
    rows = stream(80)
    head = store()
    head.hydrate(rows)
    resumed = store()
    resumed.load_state(roundtrip(head))
    late = {**rows[3], "sequence": 5000}
    with pytest.raises(SnapshotStale):
        resumed.hydrate_delta([late])


def test_a_malformed_snapshot_leaves_the_store_untouched():
    head = store()
    head.hydrate(stream(120))
    blob = roundtrip(head)
    victim = next(s for s in blob["sessions"] if s["tools"])
    victim["tools"]["ghost"] = 10_000_000
    target = store()
    target.hydrate(stream(10, seed=1))
    before = canon(target.export_state())
    with pytest.raises(SnapshotStale):
        target.load_state(blob)
    assert canon(target.export_state()) == before
    with pytest.raises(SnapshotStale):
        target.load_state({"version": insp.SNAPSHOT_VERSION})


# ---- persistence: the writer and the boot path -------------------------------------------------------------------
import asyncio  # noqa: E402

from herdr_engineering.control_plane import inspector_snapshot as snap  # noqa: E402
from herdr_engineering.control_plane.bridge import _rebuild_events  # noqa: E402


def db_row(ev):
    return {"event_id": f"id-{ev['sequence']}", "schema_version": 1, "source_timestamp": datetime.fromisoformat(ev["source_timestamp"]),
            "ingest_timestamp": datetime.fromisoformat(ev["ingest_timestamp"]), "entity_type": "inspector",
            "entity_id": ev["entity_id"], "mission_id": None, "session_id": ev["entity_id"], "sequence": ev["sequence"],
            "event_type": ev["event_type"], "payload": json.dumps(ev["payload"])}


INSERT_ROW = ("INSERT INTO fabric_events (event_id, sequence, event_type, entity_type, entity_id, session_id, payload,"
              " source_timestamp, ingest_timestamp) VALUES ($1,$2,$3,'inspector',$4,$4,$5::jsonb,$6,$7)")
_LOOP: asyncio.AbstractEventLoop | None = None      # the running test's loop: an asyncpg connection belongs to the loop that opened it


class RealLog:
    """A real throwaway Postgres holding ``fabric_events`` and ``inspector_snapshots``, as the writer sees them."""

    def __init__(self, conn):
        self.conn = conn
        self.sequences: set = set()

    def __getattr__(self, name):                # fetch, fetchval, fetchrow, execute: straight to asyncpg
        return getattr(self.conn, name)

    def add(self, rows) -> None:
        """Store the rows the log does not hold yet (the journal only ever grows)."""
        async def go():
            for r in rows:
                if r["event_id"] not in self.sequences:
                    self.sequences.add(r["event_id"])
                    await self.conn.execute(INSERT_ROW, r["event_id"], r["sequence"], r["event_type"], r["entity_id"], r["payload"],
                                            r["source_timestamp"], r["ingest_timestamp"])
        _LOOP.run_until_complete(go())

    @property
    def saved(self):
        row = _LOOP.run_until_complete(self.conn.fetchrow("SELECT * FROM inspector_snapshots WHERE id = 1"))
        return dict(row) if row else None

    @saved.setter
    def saved(self, row: dict) -> None:
        _LOOP.run_until_complete(self.conn.execute(
            "UPDATE inspector_snapshots SET watermark = $1, event_count = $2, body = $3 WHERE id = 1",
            row["watermark"], row["event_count"], row["body"]))


@pytest.fixture(scope="module")
def pg_dsn(tmp_path_factory):
    pytest.importorskip("asyncpg")
    from tests.control_plane._private_pg import private_postgres
    from tests.control_plane.test_inspector_snapshot_postgres import FABRIC, MIGRATION
    fabric = tmp_path_factory.mktemp("pg") / "fabric.sql"
    fabric.write_text(FABRIC)
    with private_postgres(fabric, MIGRATION) as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries")
        yield dsn


@pytest.fixture
def pg(pg_dsn):
    import asyncpg
    global _LOOP
    _LOOP = loop = asyncio.new_event_loop()
    conn = loop.run_until_complete(asyncpg.connect(pg_dsn))
    loop.run_until_complete(conn.execute("TRUNCATE fabric_events, inspector_snapshots"))
    try:
        yield RealLog(conn)
    finally:
        loop.run_until_complete(conn.close())
        loop.close()
        _LOOP = None


def writer_of(**kw):
    """A writer for which every stored row has settled (the rows' timestamps lie in the future)."""
    return snap.SnapshotWriter(store, interval=0, settle=-10**9, **kw)


def boot_events(rows):
    streams, _ = _rebuild_events([dict(r) for r in rows])
    return [e for s in streams.values() for e in s]


def full_state(rows):
    s = store()
    s.hydrate(boot_events(rows))
    return canon(s.export_state())


def booted(conn, rows):
    s = store()
    outcome = snap.apply_to_store(s, conn.saved, boot_events(rows))
    return outcome, canon(s.export_state())


def run(coro):
    return _LOOP.run_until_complete(coro)


def test_writer_snapshot_then_boot_equals_full_replay_and_advances(pg):
    rows = [db_row(e) for e in stream(500, seed=11)]
    conn = pg
    conn.add(rows[:400])
    writer = writer_of()
    assert run(writer.tick(conn)).startswith("written")
    conn.add(rows)                       # 100 more events arrive after the snapshot
    outcome, state = booted(conn, rows)
    assert outcome == "snapshot" and state == full_state(rows)
    assert run(writer.tick(conn)).startswith("written")
    outcome, state = booted(conn, rows)
    assert outcome == "snapshot" and state == full_state(rows)
    assert run(writer.tick(conn)) == "unchanged"


def test_a_new_writer_resumes_from_the_stored_snapshot(pg):
    rows = [db_row(e) for e in stream(300, seed=2)]
    conn = pg
    conn.add(rows[:200])
    run(writer_of().tick(conn))
    conn.add(rows)
    run(writer_of().tick(conn))
    assert booted(conn, rows) == ("snapshot", full_state(rows))


def test_boot_replays_everything_when_the_log_below_the_watermark_changed(pg):
    rows = [db_row(e) for e in stream(300, seed=4)]
    conn = pg
    conn.add(rows)
    run(writer_of().tick(conn))
    late = {**rows[10], "sequence": rows[10]["sequence"] + 0, "event_id": "late"}
    late["sequence"] = rows[-1]["sequence"] - 1                      # lands UNDER the watermark after the snapshot
    late["payload"] = json.dumps({"kind": "message", "role": "user", "text": "late", "_received_at": T0 + 5, "_sequence": 99})
    all_rows = rows + [late]
    outcome, state = booted(conn, all_rows)
    assert outcome.startswith("full:") and state == full_state(all_rows)


def test_boot_replays_everything_when_the_snapshot_is_unusable(monkeypatch, pg):
    rows = [db_row(e) for e in stream(200, seed=6)]
    conn = pg
    conn.add(rows)
    run(writer_of().tick(conn))
    good = dict(conn.saved)
    for broken in ({**good, "body": b"not gzip"}, {**good, "watermark": good["watermark"] - 1},
                   {**good, "body": snap.encode({"version": 1})}):
        conn.saved = broken
        outcome, state = booted(conn, rows)
        assert outcome.startswith("full:") and state == full_state(rows)
    conn.saved = good
    monkeypatch.setattr(insp, "rules_fingerprint", lambda: "new rules")
    outcome, state = booted(conn, rows)
    assert outcome.startswith("full:") and state == full_state(rows)     # a changed redaction rule re-sanitises everything


def test_no_snapshot_is_a_plain_full_replay(pg):
    rows = [db_row(e) for e in stream(120, seed=8)]
    pg.add(rows)
    assert booted(pg, rows) == ("full:no snapshot", full_state(rows))


def test_writer_rebuilds_when_it_finds_it_missed_an_event(pg):
    rows = [db_row(e) for e in stream(250, seed=9)]
    conn = pg
    conn.add(rows[:200])
    writer = writer_of()
    run(writer.tick(conn))
    missed = {**rows[220], "sequence": rows[199]["sequence"] - 1, "event_id": "missed"}   # committed under the watermark
    conn.add([missed])
    assert run(writer.tick(conn)).startswith("written")
    logged = rows[:200] + [missed]
    assert booted(conn, logged) == ("snapshot", full_state(logged))


def test_writer_never_raises_into_the_worker(pg):
    run(pg.execute("ALTER TABLE inspector_snapshots RENAME TO inspector_snapshots_away"))     # the table does not exist
    try:
        assert run(writer_of().tick(pg)).startswith("failed")
    finally:
        run(pg.execute("ALTER TABLE inspector_snapshots_away RENAME TO inspector_snapshots"))


def test_writer_waits_between_runs(pg):
    conn = pg
    conn.add([db_row(e) for e in stream(40, seed=1)])
    writer = writer_of(clock=lambda: 100.0)
    writer.interval = 600
    assert run(writer.tick(conn)).startswith("written")
    assert run(writer.tick(conn)) == "waiting"


def test_repo_boot_uses_the_snapshot_and_matches_a_full_boot(pg):
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    rows = [db_row(e) for e in stream(300, seed=12)]
    conn = pg
    conn.add(rows[:250])
    run(writer_of().tick(conn))

    def boot(snapshot):
        repo = ControlPlaneRepo(inspector_limits={"max_events_per_session": 25, "max_bytes_per_session": 6000})
        repo.inspector._clock = lambda: T0 + 10_000          # the synthetic timestamps lie after the real clock
        streams, order = _rebuild_events([dict(r) for r in rows])
        repo.import_state({"events": streams, "event_order": order, "inspector_snapshot": snapshot})
        return canon(repo.inspector.export_state())

    # the repo's store has the same limits as store(), so the fingerprints agree
    assert boot(conn.saved) == boot(None)


def test_snapshot_settings_are_off_unless_explicitly_enabled():
    from herdr_engineering.cli import _inspector_snapshot_settings as settings
    assert settings({}) == (False, 600.0)
    assert settings({"inspector_snapshots": {"enabled": True, "interval_seconds": 120}}) == (True, 120.0)
    for bad in ({"enabled": "yes"}, {"enabled": True, "interval_seconds": 5}, {"enabled": True, "typo": 1}):
        with pytest.raises(SystemExit):
            settings({"inspector_snapshots": bad})
    with pytest.raises(SystemExit):
        settings({"inspector_snapshots": "on"})


# ---- boot that does not even load the rows a snapshot covers ------------------------------------------------------
def skipped_boot(rows, saved, *, backfill=True):
    """What the source hands the repo when it verified the snapshot: the rows above the watermark only."""
    events = boot_events(rows)
    upto = saved["watermark"]
    row = {**saved, "covered_count": sum(1 for e in events if e["sequence"] <= upto), "skipped_upto": upto}
    kept = [e for e in events if e["sequence"] > upto]
    skipped = [e for e in events if e["sequence"] <= upto]
    s = store()
    outcome = snap.apply_to_store(s, row, kept, backfill=(lambda: skipped) if backfill else None)
    return outcome, canon(s.export_state())


def test_boot_without_the_covered_rows_equals_a_full_replay(pg):
    rows = [db_row(e) for e in stream(400, seed=31)]
    conn = pg
    conn.add(rows[:300])
    run(writer_of().tick(conn))
    assert skipped_boot(rows, conn.saved) == ("snapshot", full_state(rows))


def test_a_refused_snapshot_loads_the_skipped_rows_and_still_equals_a_full_replay(monkeypatch, pg):
    rows = [db_row(e) for e in stream(300, seed=32)]
    conn = pg
    conn.add(rows[:250])
    run(writer_of().tick(conn))
    monkeypatch.setattr(insp, "rules_fingerprint", lambda: "other rules")
    outcome, state = skipped_boot(rows, conn.saved)
    assert outcome.startswith("full:") and state == full_state(rows)


def test_a_refused_snapshot_without_a_way_to_load_the_skipped_rows_refuses_to_start(monkeypatch, pg):
    rows = [db_row(e) for e in stream(200, seed=33)]
    conn = pg
    conn.add(rows[:150])
    run(writer_of().tick(conn))
    monkeypatch.setattr(insp, "rules_fingerprint", lambda: "other rules")
    with pytest.raises(RuntimeError, match="incomplete inspector"):
        skipped_boot(rows, conn.saved, backfill=False)


def clock_store(now, **limits):
    return InspectorStore(limits={**LIMITS, **limits}, clock=lambda: now)


@pytest.mark.parametrize("later", [T0 + 4000, T0 + 40_000, T0 + 80_000])
def test_a_clock_insensitive_snapshot_loaded_later_equals_a_full_replay_run_then(later):
    """Nothing in the log can expire and no session was evicted: the snapshot is exact at any later clock."""
    rows = stream(900, seed=11)
    written = clock_store(T0 + 3000)
    written.hydrate(rows[:600])
    assert written.clock_sensitive() is None
    full = clock_store(later)
    full.hydrate(rows)
    resumed = clock_store(later)
    resumed.load_state(roundtrip(written))
    resumed.hydrate_delta(rows[600:])
    assert resumed.clock_sensitive() is None
    assert canon(resumed.export_state()) == canon(full.export_state())


def test_retention_that_can_act_makes_a_snapshot_clock_sensitive():
    """Run at a later clock, retention drops events the snapshot kept (and bumps the counters a replay would): the store is
    then not what a full replay gives, and says so."""
    rows = stream(900, seed=11)
    written = clock_store(T0 + 3000, retention_hours=1)
    written.hydrate(rows[:600])
    assert written.clock_sensitive() is None                       # nothing is older than an hour yet
    state = roundtrip(written)
    full = clock_store(T0 + 9000, retention_hours=1)
    full.hydrate(rows)
    resumed = clock_store(T0 + 9000, retention_hours=1)
    resumed.load_state(state)
    resumed.hydrate_delta(rows[600:])
    assert canon(resumed.export_state()) != canon(full.export_state())
    assert "retention" in resumed.clock_sensitive()


@pytest.mark.parametrize("limits", [{"max_total_bytes": 3000}, {"max_sessions": 3}])
def test_whole_session_evictions_make_a_snapshot_clock_sensitive_and_survive_a_roundtrip(limits):
    rows = stream(900, seed=11)
    tight = clock_store(T0 + 3000, **limits)
    tight.hydrate(rows)
    assert tight.global_evictions > 0 and "evicted" in tight.clock_sensitive()
    restored = clock_store(T0 + 3000, **limits)
    restored.load_state(roundtrip(tight))
    assert restored.global_evictions == tight.global_evictions and restored.clock_sensitive()
    roomy = clock_store(T0 + 3000)
    roomy.hydrate(rows)
    assert roomy.global_evictions == 0 and roomy.clock_sensitive() is None
