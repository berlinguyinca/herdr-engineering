"""A complete replay streams the journal: bounded memory, and the same projection a list-based replay produces.

Real Postgres (a private throwaway instance), real migrations, no fakes. ``reference_replay`` is the algorithm the
complete replay used before it streamed: read every row into one list, hydrate the ledger from it, hand the list to
``_load_full_into``. The equality tests hold the streamed result to it byte for byte.
"""
import json
import logging
import time
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

import pytest

from herdr_engineering.control_plane import inspector_snapshot as snap
from herdr_engineering.control_plane import projection_replay
from herdr_engineering.control_plane.bridge import (
    PostgresSource,
    _load_full_into,
    _LoopRunner,
    load_into,
)
from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.envelope import SourceLedger
from herdr_engineering.control_plane.inspector import InspectorStore
from herdr_engineering.control_plane.projection_checkpoint import PreparedSource, capture_projection
from herdr_engineering.control_plane.projection_recovery import _rows, feed_visible
from herdr_engineering.control_plane.projection_store import ProjectionStore
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane._private_pg import private_postgres
from tests.control_plane.test_inspector_snapshot import LIMITS, T0, stream

NOW = T0 + 10_000
MIGRATIONS = str(Path(__file__).parents[2] / "deploy/control-plane/migrations")


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


@pytest.fixture(scope="module")
def database():
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no Postgres binaries installed")
        yield dsn


@pytest.fixture
def journal(database):
    import asyncpg
    runner = _LoopRunner()

    async def connect():
        conn = await asyncpg.connect(database)
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await Migrator(conn).apply(MIGRATIONS)
        return conn

    conn = runner.run(connect())
    sources = []

    def source(**kw):
        found = PostgresSource(conn, dsn=database, run=runner.run, **kw)
        sources.append(found)
        return found

    try:
        yield conn, runner.run, source
    finally:
        for found in sources:
            if found._history_provider is not None:
                found._history_provider.close()
        runner.run(conn.close())
        runner._loop.call_soon_threadsafe(runner._loop.stop)
        runner._thread.join(3)


INSERT = ("INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,actor,"
          "source,source_sequence,source_timestamp,ingest_timestamp) "
          "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)")


async def seed(conn, rows, *, big=0):
    """Inspector rows from the snapshot suite's generator (half of them carry an envelope, with a gap), plus the
    business streams and a global preference row. ``big`` pads each inspector row so payload bytes dominate."""
    records, counter = [], 0
    for row in rows:
        counter += 1
        enveloped = counter % 2 == 0
        payload = dict(row["payload"])
        if big:
            payload["pad"] = "x" * big
        records.append((f"i{row['sequence']}", row["sequence"], row["event_type"], "inspector", row["entity_id"],
                        json.dumps(payload), json.dumps({"id": "actor-1"}) if enveloped else None,
                        "agent-a" if enveloped else None, counter + (counter // 40 if enveloped else 0) if enveloped else None,
                        datetime.fromisoformat(row["source_timestamp"]), datetime.fromisoformat(row["ingest_timestamp"])))
    base = len(rows) + 10
    stamp = datetime.fromtimestamp(T0, UTC)
    for n in range(30):
        records.append((f"svc-{n}", base + n, "ServiceRegistered", "service", "svc-one",
                        json.dumps({"service_name": "App", "host_id": "h", "port": 8000, "status": "healthy",
                                    "description": f"Version {n}"}), None, None, None, stamp, stamp))
        records.append((f"sess-{n}", base + 100 + n, "SessionUpdated", "session", "sess-one",
                        json.dumps({"host_id": "h", "mission_id": "m1", "agent_role": "dev", "model": "x",
                                    "status": "active"}), None, None, None, stamp, stamp))
    records.append(("pref-global", base + 200, "inspector.preferences", "inspector", "s0",
                    json.dumps({"scope": "global", "prefs": {"max_events_per_session": 20}, "_received_at": T0 + 5}),
                    None, None, None, stamp, stamp))
    await conn.executemany(INSERT, records)


def new_repo():
    repo = ControlPlaneRepo(now=lambda: NOW)
    repo.inspector = InspectorStore(limits=LIMITS, clock=lambda: NOW)
    return repo


def canon(capsule):
    """``last_ingest`` is the wall-clock moment a replay ran, so it legitimately differs between two replays."""
    for sess in capsule["inspector"]["sessions"]:
        sess["last_ingest"] = None
    return json.dumps(capsule, sort_keys=True, default=str)


def reference_replay(conn, run):
    """The complete replay as it was before it streamed: every row in one list."""
    repo = new_repo()

    async def read():
        async with ProjectionStore(conn).snapshot() as point:
            structured = {name: [dict(r) for r in await conn.fetch(f"SELECT * FROM {name}")]
                          for name in ("missions", "sessions", "services", "hosts")}
            raw = await _rows(conn, "SELECT * FROM fabric_events ORDER BY (projection_position IS NOT NULL),"
                                    "projection_position NULLS FIRST,ingest_timestamp,sequence,event_id")
            return structured, raw, {**point, "raw_rows": len(raw), "public_rows": sum(feed_visible(r) for r in raw)}

    structured, rows, coverage = run(read())
    ledger = SourceLedger(now=repo._now)
    ledger.hydrate(rows, preserve_order=True)
    rows.sort(key=lambda row: (row["ingest_timestamp"].isoformat(), row["sequence"], row["event_id"],
                               str((row.get("actor") or {}).get("id") or "")))
    _load_full_into(repo, PreparedSource(structured, rows, source_ledger=ledger.export_checkpoint()),
                    capture_event_core=True)
    return repo, coverage


def streamed_replay(source):
    repo = new_repo()
    load_into(repo, source)
    return repo


def test_streamed_replay_matches_the_list_based_replay(journal):
    conn, run, source = journal
    run(seed(conn, stream(900)))
    reference, coverage = reference_replay(conn, run)
    found = source()
    streamed = streamed_replay(found)
    assert found.recovery_info["mode"] == "full_replay"
    assert streamed._checkpoint_coverage["raw_rows"] == coverage["raw_rows"] == 900 + 1 + 1 + 60
    assert streamed._checkpoint_coverage["public_rows"] == coverage["public_rows"]
    want = capture_projection(reference, reference._checkpoint_event_core, coverage=coverage)
    got = capture_projection(streamed, streamed._checkpoint_event_core, coverage=streamed._checkpoint_coverage)
    assert want["inspector"]["sessions"], "the synthetic journal must populate the inspector"
    assert want["repo"]["source_ledger"]["sources"], "the synthetic journal must populate the ledger"
    assert canon(got) == canon(want)
    assert streamed._checkpoint_inspector_preferences == reference._checkpoint_inspector_preferences != []


def test_streamed_replay_is_exact_across_many_sorted_runs_and_batches(journal, monkeypatch):
    """Production crosses thousands of sorted runs and batches, with shared fabric sequences straddling batch edges.
    A batch of 7 puts the same 600 rows through ~86 runs, the run merge and the (sequence, tie) lookup."""
    conn, run, source = journal
    monkeypatch.setattr(projection_replay, "BATCH", 7)
    rows = stream(600, seed=11)
    for n, row in enumerate(rows[:-1]):
        if n % 7 == 0:
            row["payload"]["_received_at"] = T0 + (n * 37) % 1500
        if n % 3 == 0:
            row["sequence"] = rows[n + 1]["sequence"]                       # runs of rows sharing one sequence
    for n, row in enumerate(rows):
        row["event_id"] = f"i{n}"
    run(seed_unique(conn, rows))
    reference, coverage = reference_replay(conn, run)
    streamed = streamed_replay(source())
    want = capture_projection(reference, reference._checkpoint_event_core, coverage=coverage)
    got = capture_projection(streamed, streamed._checkpoint_event_core, coverage=streamed._checkpoint_coverage)
    assert want["inspector"]["sessions"]
    assert canon(got) == canon(want)


def test_streamed_replay_is_order_exact_with_out_of_order_receive_times(journal):
    """Rows whose receive time order differs from their fabric order, ties on the fabric sequence across sessions,
    and a payload clock that is missing, non-numeric or in the future all exercise the key and the batch seams."""
    conn, run, source = journal
    rows = stream(600, seed=11)
    for n, row in enumerate(rows[:-1]):
        if n % 7 == 0:
            row["payload"]["_received_at"] = T0 + (n * 37) % 1500          # reorders against sequence
        elif n % 11 == 0:
            del row["payload"]["_received_at"]                              # falls back to the row timestamps
        elif n % 13 == 0:
            row["payload"]["_received_at"] = "later"                        # not a number
        elif n % 17 == 0:
            row["payload"]["_received_at"] = T0 + 10 ** 9                   # clamped to the clock
        if n % 5 == 0:
            row["sequence"] = rows[n + 1]["sequence"]                       # two rows share one fabric sequence
    for n, row in enumerate(rows):
        row["event_id"] = f"i{n}"
    run(seed_unique(conn, rows))
    reference, coverage = reference_replay(conn, run)
    streamed = streamed_replay(source())
    want = capture_projection(reference, reference._checkpoint_event_core, coverage=coverage)
    got = capture_projection(streamed, streamed._checkpoint_event_core, coverage=streamed._checkpoint_coverage)
    assert canon(got) == canon(want)


async def seed_unique(conn, rows):
    for row in rows:
        await conn.execute(INSERT, row["event_id"], row["sequence"], row["event_type"], "inspector", row["entity_id"],
                           json.dumps(row["payload"]), None, None, None,
                           datetime.fromisoformat(row["source_timestamp"]), datetime.fromisoformat(row["ingest_timestamp"]))


def inspector_factory():
    return InspectorStore(limits=LIMITS, clock=lambda: NOW)


def test_memory_does_not_grow_with_the_inspector_rows(journal):
    """3,000 inspector rows of ~6 KB each (18 MB of journal) next to a handful of business rows. The list-based replay
    holds every row; the streamed one holds the business rows, packed keys and one batch of 100."""
    conn, run, source = journal
    pad = 6000
    run(seed(conn, stream(3000, seed=3), big=pad))
    journal_bytes = 3000 * pad

    tracemalloc.start()
    try:
        async def listed():
            async with ProjectionStore(conn).snapshot():
                return await _rows(conn, "SELECT * FROM fabric_events")

        rows = run(listed())
        old_peak = tracemalloc.get_traced_memory()[1]
        del rows
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]

        async def streamed():
            async with ProjectionStore(conn).snapshot():
                return await projection_replay.stream_complete_replay(
                    conn, inspector_factory, lambda: SourceLedger(now=lambda: NOW), batch=100)

        result = run(streamed())
        new_peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert old_peak > journal_bytes, "the list-based read must hold the whole journal"
    assert new_peak < journal_bytes / 4, f"streamed replay peaked at {new_peak} bytes for {journal_bytes} of journal"
    assert result["raw_rows"] == 3000 + 2 + 60
    assert result["inspector_rows"] == 3000 + 2
    assert len(result["rows"]) == 60, "only the business rows are retained"


def test_progress_lines_report_rows_elapsed_and_rss(journal, monkeypatch, caplog):
    conn, run, source = journal
    run(seed(conn, stream(300)))
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 100)
    with caplog.at_level(logging.INFO, logger=projection_replay.log.name):
        streamed_replay(source())
    lines = [r.getMessage() for r in caplog.records if "checkpoint replay phase=" in r.getMessage()]
    journal_lines = [line for line in lines if "phase=journal rows=" in line]
    assert journal_lines and all("elapsed_s=" in line and "rss_mb=" in line for line in journal_lines)
    assert any("phase=inspector order keys rows=" in line for line in lines)
    assert any("phase=inspector hydrate rows=" in line and "/302" in line for line in lines)
    assert projection_replay.rss_bytes() > 0


async def archive_inspector(conn, upto):
    """What ``inspector_archive`` does to old rows: one statement deletes them and inserts them into the archive."""
    columns = ", ".join(f'"{r["name"]}"' for r in await conn.fetch(
        "SELECT a.attname AS name FROM pg_attribute a WHERE a.attrelid = 'fabric_events'::regclass "
        "AND a.attnum > 0 AND NOT a.attisdropped"))
    return await conn.fetchval(
        f"WITH moved AS (DELETE FROM fabric_events WHERE sequence <= $1 AND entity_type = 'inspector' RETURNING *), "
        f"ins AS (INSERT INTO fabric_events_archive ({columns}, archived_at) SELECT {columns}, now() FROM moved "
        f"RETURNING 1) SELECT count(*) FROM ins", upto)


def compare(journal_run, conn, found):
    reference, coverage = reference_replay(conn, journal_run)
    streamed = streamed_replay(found)
    want = capture_projection(reference, reference._checkpoint_event_core, coverage=coverage)
    got = capture_projection(streamed, streamed._checkpoint_event_core, coverage=streamed._checkpoint_coverage)
    return reference, streamed, want, got


def test_archived_inspector_rows_are_not_lost_when_the_snapshot_covers_them(journal, monkeypatch, caplog):
    """``inspector_archive`` moves old rows into ``fabric_events_archive``; the snapshot is then their only cover. A
    complete replay must keep them: it may not read ``fabric_events`` alone, or the published capsule loses them."""
    conn, run, source = journal
    rows = stream(500, seed=5)
    for n, row in enumerate(rows):
        row["event_id"] = f"i{n}"
    run(seed_unique(conn, rows[:460]))
    writer = snap.SnapshotWriter(inspector_factory, interval=0, settle=-10**9)
    assert run(writer.tick(conn)).startswith("written")
    run(seed_unique(conn, rows[460:]))                    # rows the snapshot has not seen: the delta
    reference, coverage = reference_replay(conn, run)
    assert run(archive_inspector(conn, 300)) == 300
    want = capture_projection(reference, reference._checkpoint_event_core, coverage=coverage)
    assert want["inspector"]["sessions"]
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    for enabled in (True, False):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=projection_replay.log.name):
            streamed = streamed_replay(source(inspector_snapshots=enabled))
        totals = {line.rsplit("/", 1)[1].split()[0] for line in (r.getMessage() for r in caplog.records)
                  if "phase=inspector hydrate rows=" in line}
        assert totals == ({"41"} if enabled else {"501"}), "the snapshot must stand in for the 300 archived rows"
        got = capture_projection(streamed, streamed._checkpoint_event_core, coverage=streamed._checkpoint_coverage)
        got["coverage"] = want["coverage"]
        assert canon(got) == canon(want), f"inspector_snapshots={enabled}"
        assert streamed.inspector.replay_count == reference.inspector.replay_count == 501


def test_a_snapshot_refused_midway_still_replays_the_archive(journal):
    """A snapshot written under other limits is refused; the replay starts over from the live journal and the archive."""
    conn, run, source = journal
    rows = stream(300, seed=9)
    for n, row in enumerate(rows):
        row["event_id"] = f"i{n}"
    run(seed_unique(conn, rows))
    assert run(snap.SnapshotWriter(lambda: InspectorStore(limits={"max_events_per_session": 5}, clock=lambda: NOW),
                                   interval=0, settle=-10**9).tick(conn)).startswith("written")
    reference, coverage = reference_replay(conn, run)
    assert run(archive_inspector(conn, 150)) == 150
    streamed = streamed_replay(source(inspector_snapshots=True))
    assert streamed.inspector.replay_count == reference.inspector.replay_count


def test_global_preferences_reach_the_repo_in_the_old_order(journal):
    """The list-based path sorted rows by (ingest, sequence, event_id, actor) before folding them. Several global
    preference rows with NULL and set projection positions and an ingest order unlike the journal's must come out so."""
    conn, run, source = journal
    stamp = datetime.fromtimestamp(T0, UTC)
    records = []
    for n, (sid, ingest) in enumerate([("s2", 40), ("s0", 10), ("s1", 30), ("s2", 20), ("s0", 50), ("s3", 5)]):
        records.append((f"pref-{n}", 10 + n, "inspector.preferences", "inspector", sid,
                        json.dumps({"scope": "global", "prefs": {"max_events_per_session": 10 + n}, "_received_at": T0 + ingest}),
                        None, None, None, stamp, datetime.fromtimestamp(T0 + ingest, UTC)))
    run(conn.executemany(INSERT, records))
    run(conn.execute("UPDATE fabric_events SET projection_position = NULL WHERE event_id IN ('pref-1', 'pref-4')"))
    run(conn.execute("UPDATE fabric_events SET projection_position = 1000 - sequence WHERE event_id IN ('pref-0', 'pref-5')"))
    reference, streamed, want, got = compare(run, conn, source())
    assert len(reference._checkpoint_inspector_preferences) == 6
    assert [p["event_id"] for p in streamed._checkpoint_inspector_preferences] == \
           [p["event_id"] for p in reference._checkpoint_inspector_preferences]
    assert canon(got) == canon(want)


def test_ties_between_sessions_replay_in_the_old_order(journal):
    """Rows with no receive time, one shared ingest time and the same per-session sequence tie on the replay key. The
    old hydrate kept the list order: sessions by first appearance, then ingest order. LRU order, eviction and
    ``last_event`` all depend on it."""
    conn, run, source = journal
    base = datetime.fromtimestamp(T0, UTC)
    shared = datetime.fromtimestamp(T0 + 100, UTC)
    records, seq = [], 0

    def add(event_id, sid, ingest, text, **extra):
        nonlocal seq
        seq += 1
        records.append((event_id, seq, "inspector.message", "inspector", sid,
                        json.dumps({"kind": "message", "role": "user", "text": text, **extra}),
                        None, None, None, base, ingest))

    for n, sid in enumerate(["sC", "sB", "sA", "sD", "sE", "sF"]):       # first appearance: C, B, A, D, E, F
        add(f"early-{n}", sid, datetime.fromtimestamp(T0 + n, UTC), f"early {sid}", _received_at=T0 + n, _sequence=1)
    for n, sid in enumerate(["sA", "sB", "sC", "sF", "sE", "sD"]):       # fabric order: A, B, C, F, E, D
        add(f"tie-{n}", sid, shared, f"tie {sid}", _sequence=7)
    for n, sid in enumerate(["sB", "sA", "sB", "sA"]):
        add(f"again-{n}", sid, shared, f"again {sid} {n}", _sequence=8)
    run(conn.executemany(INSERT, records))
    reference, streamed, want, got = compare(run, conn, source())
    order = [s["session_id"] for s in want["inspector"]["sessions"]]
    assert sorted(order) == ["sA", "sB", "sC", "sD", "sE", "sF"]
    assert [s["session_id"] for s in got["inspector"]["sessions"]] == order
    assert canon(got) == canon(want)
    assert order != sorted(order, key=lambda sid: "ABCDEF".index(sid[1])), "the tie must change the LRU order"


# --- the checkpoint prewarm (refresh_checkpoint) uses the stored inspector snapshot ------------------------------------

def published_capsule(conn, run):
    """The capsule the last checkpoint pass published; the checkpoint table is emptied so the next pass replays again."""
    from herdr_engineering.control_plane.projection_store import decode_checkpoint

    async def take():
        row = await conn.fetchrow("SELECT state, checksum FROM projection_checkpoints ORDER BY created_at DESC LIMIT 1")
        await conn.execute("DELETE FROM projection_checkpoints")
        capsule = decode_checkpoint(row["state"], row["checksum"])
        capsule["coverage"].pop("replay_floor")           # control-table state that a first pass moves, not a projection
        for sess in capsule["inspector"]["sessions"]:     # a tool call's start is the clock of the pass that folded it
            for event in sess["events"]:
                event.pop("t0", None)
                event["data"].pop("duration_ms", None)
        return capsule

    return run(take())


def hydrate_totals(caplog):
    return {line.rsplit("/", 1)[1].split()[0] for line in (r.getMessage() for r in caplog.records)
            if "phase=inspector hydrate rows=" in line}


CONFIG = {"max_events": 25, "max_bytes": 6000}        # control_plane.inspector_limits as the fleet file spells it


def prewarm(database, caplog, config=CONFIG, **options):
    from herdr_engineering.control_plane.projection_refresh import refresh_checkpoint
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=projection_replay.log.name):
        result = refresh_checkpoint(database, inspector_limits=config, **options)
    assert result["recovery_info"]["mode"] == "full_replay"
    return result


def seed_with_snapshot(conn, run, config=CONFIG, *, total=500, covered=460, age=5000):
    """Rows ``age`` seconds old, a snapshot written (as the worker writes it) after the first ``covered``, then the delta."""
    rows = stream(total, seed=5)
    back = T0 - (time.time() - age)             # the prewarm reads the real clock: no row may be ahead of it
    for n, row in enumerate(rows):
        row["event_id"] = f"i{n}"
        row["source_timestamp"] = iso(datetime.fromisoformat(row["source_timestamp"]).timestamp() - back)
        row["ingest_timestamp"] = iso(datetime.fromisoformat(row["ingest_timestamp"]).timestamp() - back)
        row["payload"]["_received_at"] -= back
    run(seed_unique(conn, rows[:covered]))
    writer = snap.SnapshotWriter(lambda: InspectorStore.from_config(config), interval=0, settle=-10**9)
    assert run(writer.tick(conn)).startswith("written")
    run(seed_unique(conn, rows[covered:]))             # rows above the snapshot's watermark: the delta


def used_the_snapshot(caplog):
    return any("boot inspector replay: snapshot" in r.getMessage() for r in caplog.records)


def refusal(caplog):
    return next((r.getMessage() for r in caplog.records if "stored inspector snapshot ignored" in r.getMessage()), None)


def assert_same_as_a_snapshot_free_prewarm(journal, database, caplog, config=CONFIG):
    conn, run, _ = journal
    got = published_capsule(conn, run)
    prewarm(database, caplog, config, inspector_snapshots=False)
    assert hydrate_totals(caplog) == {"501"}
    assert got["inspector"]["sessions"]
    assert canon(got) == canon(published_capsule(conn, run))


def test_prewarm_uses_the_stored_snapshot_and_publishes_the_same_capsule(journal, database, monkeypatch, caplog):
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    seed_with_snapshot(conn, run)
    prewarm(database, caplog, inspector_snapshots=True)
    assert hydrate_totals(caplog) == {"41"}, "only the rows above the snapshot watermark may be hydrated"
    assert used_the_snapshot(caplog)
    assert_same_as_a_snapshot_free_prewarm(journal, database, caplog)


def test_prewarm_does_not_read_the_snapshot_unless_the_config_enables_it(journal, database, monkeypatch, caplog):
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    seed_with_snapshot(conn, run)
    prewarm(database, caplog)
    assert hydrate_totals(caplog) == {"501"} and not used_the_snapshot(caplog)


def test_prewarm_uses_the_snapshot_under_non_default_roles(journal, database, monkeypatch, caplog):
    """The worker writes the snapshot from InspectorStore.from_config (roles included); the prewarm must build the store it
    compares against with the same roles, or the fingerprints never agree."""
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    config = {**CONFIG, "reasoning_role": "viewer", "sensitive_role": "viewer"}
    seed_with_snapshot(conn, run, config)
    prewarm(database, caplog, config, inspector_snapshots=True)
    assert hydrate_totals(caplog) == {"41"} and used_the_snapshot(caplog), refusal(caplog)
    assert_same_as_a_snapshot_free_prewarm(journal, database, caplog, config)


def test_prewarm_falls_back_to_a_full_hydrate_when_the_fold_version_differs(journal, database, monkeypatch, caplog):
    from herdr_engineering.control_plane import inspector
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    with monkeypatch.context() as older:
        older.setattr(inspector, "FOLD_VERSION", inspector.FOLD_VERSION - 1)     # the snapshot was written by older fold code
        seed_with_snapshot(conn, run)
    prewarm(database, caplog, inspector_snapshots=True)
    assert hydrate_totals(caplog) == {"501"} and "fold version" in refusal(caplog)
    assert_same_as_a_snapshot_free_prewarm(journal, database, caplog)


def test_prewarm_falls_back_when_the_snapshot_was_written_under_other_limits(journal, database, monkeypatch, caplog):
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    seed_with_snapshot(conn, run, {"max_events": 10, "max_bytes": 6000})
    prewarm(database, caplog, inspector_snapshots=True)
    assert hydrate_totals(caplog) == {"501"} and refusal(caplog)
    assert_same_as_a_snapshot_free_prewarm(journal, database, caplog)


@pytest.mark.parametrize("extra, age, why", [({"max_total_bytes": 4000}, 5000, "evicted"),
                                              ({"max_sessions": 3}, 5000, "evicted"),
                                              ({}, 30 * 3600, "retention")])
def test_prewarm_falls_back_when_the_clock_could_change_the_result(journal, database, monkeypatch, caplog, extra, age, why):
    """Whole-session eviction and retention are relative to the clock of the pass that folds. A snapshot that went through
    either is not what a replay run now would give, so every row is hydrated."""
    conn, run, _ = journal
    monkeypatch.setattr(projection_replay, "PROGRESS_ROWS", 10)
    config = {**CONFIG, **extra}
    seed_with_snapshot(conn, run, config, age=age)
    prewarm(database, caplog, config, inspector_snapshots=True)
    assert hydrate_totals(caplog) == {"501"} and why in refusal(caplog)
    assert_same_as_a_snapshot_free_prewarm(journal, database, caplog, config)


def test_snapshot_fingerprint_tracks_the_fold_version(monkeypatch):
    from herdr_engineering.control_plane import inspector
    before = inspector.InspectorStore(limits=LIMITS).snapshot_fingerprint()
    monkeypatch.setattr(inspector, "FOLD_VERSION", inspector.FOLD_VERSION + 1)
    assert inspector.InspectorStore(limits=LIMITS).snapshot_fingerprint() != before
