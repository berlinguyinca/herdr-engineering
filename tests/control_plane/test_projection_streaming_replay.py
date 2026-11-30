"""A complete replay streams the journal: bounded memory, and the same projection a list-based replay produces.

Real Postgres (a private throwaway instance), real migrations, no fakes. ``reference_replay`` is the algorithm the
complete replay used before it streamed: read every row into one list, hydrate the ledger from it, hand the list to
``_load_full_into``. The equality tests hold the streamed result to it byte for byte.
"""
import json
import logging
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

import pytest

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

    def source():
        found = PostgresSource(conn, dsn=database, run=runner.run)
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
