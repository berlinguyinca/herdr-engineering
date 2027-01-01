"""The count that proves a snapshot complete: same answer as reading every row, served from the sequence index."""
import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from herdr_engineering.control_plane import inspector_snapshot as snap
from herdr_engineering.control_plane.bridge import PostgresSource
from herdr_engineering.control_plane.projection_replay import _stored_snapshot
from tests.control_plane._private_pg import private_postgres
from tests.control_plane.test_inspector_snapshot_postgres import FABRIC
from tests.control_plane.test_inspector_snapshot_rebuild import INDEX_MIGRATION, MIGRATIONS

STREAM_INDEX = "CREATE INDEX idx_fabric_events_stream ON fabric_events(entity_type, entity_id, sequence);"
INSERT = ("INSERT INTO fabric_events (event_id, sequence, event_type, entity_type, entity_id, payload, source_timestamp,"
          " ingest_timestamp) VALUES ($1, $2, 'inspector.message', $3, $4, '{}', $5, $5)")
NAIVE = ("SELECT count(*) FROM fabric_events WHERE entity_type = 'inspector' AND entity_id IS NOT NULL AND entity_id <> ''"
         " AND sequence <= $1 AND ingest_timestamp < $2")
WATERMARK = 1_798_663_637_206


def with_journal(tmp_path, scenario):
    """Run ``scenario(conn)`` over a journal with every kind of row the count must include or leave out."""
    asyncpg = pytest.importorskip("asyncpg")
    fabric = tmp_path / "fabric.sql"
    fabric.write_text(FABRIC + STREAM_INDEX)
    with private_postgres(fabric, MIGRATIONS / "0030_inspector_snapshots.sql", INDEX_MIGRATION) as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries")

        async def go():
            conn = await asyncpg.connect(dsn)
            try:
                now = datetime.now(UTC)
                old, fresh = now - timedelta(days=1), now
                rows = [(f"settled-{i}", WATERMARK - i * 60_000, "inspector", "s1", old) for i in range(3000)]
                rows += [(f"fresh-{i}", WATERMARK - i, "inspector", "s1", fresh) for i in range(7)]
                rows += [(f"fresh-blank-{i}", WATERMARK - i, "inspector", "", fresh) for i in range(2)]
                rows += [(f"above-{i}", WATERMARK + 1 + i, "inspector", "s1", old) for i in range(11)]
                rows += [("null-id", WATERMARK - 5, "inspector", None, old), ("blank-id", WATERMARK - 6, "inspector", "", old),
                         ("other", WATERMARK - 7, "service", "s1", old)]
                await conn.executemany(INSERT, rows)
                await conn.execute("VACUUM ANALYZE fabric_events")
                return await scenario(conn, now)
            finally:
                await conn.close()

        return asyncio.run(go())


@pytest.mark.integration
def test_the_writers_count_leaves_out_blank_ids_unsettled_rows_and_rows_above_the_watermark(tmp_path):
    async def scenario(conn, now):
        writer = snap.SnapshotWriter(lambda: None, settle=3600.0)
        cutoff = now - timedelta(hours=1)
        assert await conn.fetchval(NAIVE, WATERMARK, cutoff) == 3000
        return [await writer._covered(conn, WATERMARK), await writer._covered(conn, WATERMARK, cutoff),
                await writer._covered(conn, WATERMARK, cutoff, distinct=True), await snap.live_inspector_count(conn, WATERMARK)]

    assert with_journal(tmp_path, scenario) == [3000, 3000, 3000, 3007]     # the last one counts unsettled rows too


@pytest.mark.integration
def test_the_count_reads_the_sequence_index_and_not_the_rows(tmp_path):
    """Reading ``entity_id`` or ``ingest_timestamp`` of every row took over two minutes on a 36M-event log, so the
    worker's statement timeout ended each tick and no snapshot was written for two days."""
    async def scenario(conn, now):
        await conn.execute("SET enable_seqscan = off; SET enable_bitmapscan = off")
        return [["\n".join(r[0] for r in await conn.fetch("EXPLAIN " + sql, *args))] for sql, args in (
            (snap.live_count_sql(), (WATERMARK,)),
            (snap.live_count_sql(settled_before="$2"), (WATERMARK, now)))]

    for (plan,) in with_journal(tmp_path, scenario):
        whole_log = plan.split("InitPlan 2")[0]
        assert "Index Only Scan using idx_fabric_events_inspector_sequence" in whole_log, plan
        assert "Filter" not in whole_log and "Seq Scan" not in plan, plan


@pytest.mark.integration
def test_a_failed_tick_names_the_error(tmp_path, caplog):
    class Broken:
        async def fetchrow(self, *_):
            raise TimeoutError

    writer = snap.SnapshotWriter(lambda: None, interval=0)
    assert asyncio.run(writer.tick(Broken())) == "failed: TimeoutError"
    assert "inspector snapshot failed: TimeoutError" in caplog.text


@pytest.mark.integration
def test_an_unsettled_row_is_left_out_only_within_the_newest_slice(tmp_path):
    """Older unsettled rows are counted on purpose: the count then differs and the rebuild comes before they settle."""
    async def scenario(conn, now):
        cutoff = now - timedelta(hours=1)
        sql = snap.live_count_sql(settled_before="$2")
        counts = [await conn.fetchval(sql, WATERMARK, cutoff)]
        for name, below in (("inside", snap._UNSETTLED_SPAN_MS - 1), ("boundary", snap._UNSETTLED_SPAN_MS)):
            await conn.execute(INSERT, name, WATERMARK - below, "inspector", "s1", now)
            counts.append(await conn.fetchval(sql, WATERMARK, cutoff))
        return counts

    assert with_journal(tmp_path, scenario) == [3000, 3000, 3001]


@pytest.mark.integration
def test_both_restore_paths_accept_a_snapshot_over_blank_ids_and_refuse_a_wrong_count(tmp_path):
    async def scenario(conn, now):
        source = PostgresSource("postgresql://unused", inspector_snapshots=True)
        accepted = []
        for count in (3007, 3006):
            await conn.execute(
                "INSERT INTO inspector_snapshots (id, schema_version, fingerprint, watermark, event_count, body, created_at)"
                " VALUES (1, 1, 'test', $1, $2, $3, now()) ON CONFLICT (id) DO UPDATE SET event_count = EXCLUDED.event_count",
                WATERMARK, count, b"{}")
            _, skipped_upto = await source._inspector_snapshot_row(conn)
            accepted.append((skipped_upto, await _stored_snapshot(conn) is not None))
        return accepted

    assert with_journal(tmp_path, scenario) == [(WATERMARK, True), (None, False)]
