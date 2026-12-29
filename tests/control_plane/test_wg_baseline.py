"""Pruning preserves every input to subsequent work-graph refolds."""

from datetime import UTC, datetime, timedelta

from herdr_engineering.control_plane.wg_assertion_prune import PruneConfig, prune
from herdr_engineering.control_plane.work_graph_store import WorkGraphStore
from tests.control_plane.wg_pg import wg as graph
from tests.control_plane.wg_pg import wg_pg as postgres
from tests.control_plane.work_graph_events import scenario

wg = graph
wg_pg = postgres


def test_old_assertions_leave_hot_table_without_changing_refolds(wg):
    store = WorkGraphStore(wg.pool)
    events = scenario().events
    now = datetime.now(UTC)
    for index, event in enumerate(events):
        event["source_timestamp"] = now - timedelta(days=100, seconds=index)
    events[0]["source_timestamp"] = now
    wg.run(store.apply_events(events))
    before = wg.run(store.dump())
    counts = wg.run(store.status())["counts"]
    active = PruneConfig(enabled=True, dry_run=False, ttl_days=90, batch_size=7)

    async def exercise():
        async with wg.pool.acquire() as conn:
            fresh = await conn.fetch(
                "SELECT * FROM wg_assertion WHERE occurred_at > now()-interval '90 days' ORDER BY seq"
            )
            assert 0 < len(fresh) < counts["assertions"]
            assert await prune(conn, active) == counts["assertions"] - len(fresh)
            assert await prune(conn, active) == 0
            assert await conn.fetch("SELECT * FROM wg_assertion ORDER BY seq") == fresh
            touched = {}
            for kind in ("entity", "edge", "fact"):
                rows = await conn.fetch(
                    "SELECT subject_id FROM wg_assertion_baseline WHERE subject_kind=$1", kind
                )
                touched[kind] = {r["subject_id"] for r in rows}
            async with conn.transaction():
                await store._refold(conn, touched)

    wg.run(exercise())
    assert wg.run(store.status())["counts"] == counts
    assert wg.run(store.dump()) == before
    assert wg.run(store.apply_events(events))["duplicates"] == len(events)
    wg.run(store.clear_projection())
    assert wg.run(wg.pool.fetchval("SELECT count(*) FROM wg_assertion_baseline")) == 0


def test_refuses_ambiguous_prune_configuration():
    import pytest

    for value in ({"enabled": "false"}, {"dry_run": 0}, {"ttl_days": True}, {"batch_size": 1.5}):
        with pytest.raises(ValueError):
            PruneConfig(**value)


def test_conflicting_baseline_rolls_back_the_move(wg):
    import asyncpg
    import pytest

    store = WorkGraphStore(wg.pool)
    wg.run(store.apply_events(scenario().events))

    async def exercise():
        async with wg.pool.acquire() as conn:
            await conn.execute("UPDATE wg_assertion SET occurred_at=now()-interval '100 days'")
            await conn.execute("""INSERT INTO wg_assertion_baseline
                SELECT aid,event_key,source,source_sequence,occurred_at,rank,subject_kind,subject_id,mode,body
                FROM wg_assertion ORDER BY aid LIMIT 1""")
            before = await conn.fetchval("SELECT count(*) FROM wg_assertion")
            with pytest.raises(asyncpg.UniqueViolationError):
                await prune(conn, PruneConfig(enabled=True, dry_run=False))
            assert await conn.fetchval("SELECT count(*) FROM wg_assertion") == before

    wg.run(exercise())


def test_rollback_restores_evidence_and_nested_prune_is_refused(wg):
    import pytest

    from tests.control_plane.test_work_graph_sync import MIGRATIONS, _sql_blocks

    store = WorkGraphStore(wg.pool)
    wg.run(store.apply_events(scenario().events))
    active = PruneConfig(enabled=True, dry_run=False)
    _, down = _sql_blocks(MIGRATIONS / "0065_wg_assertion_baseline.sql")

    async def exercise():
        async with wg.pool.acquire() as conn:
            await conn.execute("UPDATE wg_assertion SET occurred_at=now()-interval '100 days'")
            query = "SELECT to_jsonb(a)-'seq' FROM wg_assertion a ORDER BY aid"
            before = await conn.fetch(query)
            async with conn.transaction():
                with pytest.raises(ValueError, match="outside a transaction"):
                    await prune(conn, active)
            assert await prune(conn, active) == len(before) > 0
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(down)
                assert await conn.fetch(query) == before
            finally:
                await tx.rollback()

    wg.run(exercise())
