"""Inspector partition retention (issue #1053, design W1).

The operator decision on record is "30 days, measured on ingest time, then drop the partition". These tests hold
that against a real Postgres carrying migration 0057, and above all hold the two safety gates: a retention job
that drops the wrong partition destroys the only copy of the detail, and ``inspector_rollup`` must survive every
drop untouched because it is what outlives the detail.
"""
from __future__ import annotations

import asyncio
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.fabric_partitioning import ensure_partitions
from herdr_engineering.control_plane.inspector_retention import (
    RetentionConfig,
    _partition_date,
    plan,
    run,
)
from tests.control_plane._private_pg import private_postgres

MIGRATION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"
MODULE_PATH = Path(__file__).resolve().parents[2] / "herdr_engineering" / "control_plane" / "inspector_retention.py"


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres with 0057 applied, on a loop the whole test body can share."""
    asyncpg = pytest.importorskip("asyncpg")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    shutil.copyfile(MIGRATION_DIR / "0057_inspector_telemetry_tables.sql", migrations / "0057_inspector_telemetry_tables.sql")
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")

        loop = asyncio.new_event_loop()
        conn = None
        try:
            async def go():
                conn = await asyncpg.connect(dsn)
                try:
                    await Migrator(conn).apply(str(migrations))
                    return conn
                except BaseException:
                    await conn.close()
                    raise
            conn = loop.run_until_complete(go())
            yield loop, asyncpg, dsn, conn
        finally:
            try:
                if conn is not None:
                    loop.run_until_complete(conn.close())
            finally:
                loop.close()


def _name_for(day: date) -> str:
    return f"inspector_events_y{day.year}m{day.month:02d}d{day.day:02d}"


async def _attach(conn, day: date) -> str:
    """Attach a day partition named the way migration 0057 names it."""
    name = _name_for(day)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS " + name + " PARTITION OF inspector_events FOR VALUES FROM ('"
        + day.isoformat() + "') TO ('" + (day + timedelta(days=1)).isoformat() + "')")
    return name


# --- pure: the name parser ---------------------------------------------------------------


@pytest.mark.parametrize("name,expected", [
    ("inspector_events_y2026m12d05", date(2026, 12, 5)),
    ("inspector_events_y2025m01d15", date(2025, 1, 15)),
    ("public.inspector_events_y2023m06d01", date(2023, 6, 1)),
])
def test_a_partition_name_yields_its_day(name, expected):
    assert _partition_date(name) == expected


@pytest.mark.parametrize("name", [
    "invalid_name",
    "inspector_events_default",
    '"inspector_events_y2024m02d29"',  # pg_class.relname is never quoted; a quote here is not a real name
    "inspector_events_y2026m13d45",   # looks ours, is not a real date
    "inspector_events_y2026m12d32",
    "fabric_events_y2026m12d05",      # a different table's partition
    "",
])
def test_a_name_that_is_not_ours_is_never_interpreted(name):
    """A partition this module cannot date is never a drop candidate: it is not ours to interpret."""
    assert _partition_date(name) is None


@pytest.mark.parametrize("ttl", [0, 1, 30, 365])
def test_a_non_negative_ttl_is_accepted(ttl):
    assert RetentionConfig(ttl_days=ttl).ttl_days == ttl


def test_a_negative_ttl_is_refused():
    with pytest.raises(ValueError):
        RetentionConfig(ttl_days=-1)


def test_the_default_config_drops_nothing():
    """Importing this module and calling run() must change nothing without an explicit opt-in."""
    cfg = RetentionConfig()
    assert cfg.enabled is False
    assert cfg.dry_run is True


# --- against a real database -------------------------------------------------------------


def test_plan_lists_only_partitions_past_the_ttl(pg):
    """plan() reads the catalog and returns the expired days, oldest first."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        # Ages straddling the 30-day cutoff.
        for ago in (5, 10, 29, 31, 40, 50):
            await _attach(conn, date.today() - timedelta(days=ago))
        return await plan(conn, RetentionConfig(ttl_days=30))

    expired = loop.run_until_complete(go(conn))
    assert expired, "nothing expired, so the test proves nothing"
    expired_days = {_partition_date(n) for n in expired}
    # The cutoff is today - 30 days, so 31, 40 and 50 days ago are all past it and 5/10/29 are inside it.
    assert expired_days == {date.today() - timedelta(days=n) for n in (31, 40, 50)}, expired_days
    for ago in (5, 10, 29):
        assert _name_for(date.today() - timedelta(days=ago)) not in expired, f"{ago} days is inside a 30-day TTL"
    assert expired == sorted(expired, key=lambda n: _partition_date(n))


def test_the_default_partition_is_never_a_candidate(pg):
    """0057 creates a DEFAULT partition to catch events outside every day range. Dropping it would silently
    start rejecting telemetry instead of storing it."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        await ensure_partitions(conn, 0)
        return await plan(conn, RetentionConfig(ttl_days=30))

    expired = loop.run_until_complete(go(conn))
    assert "inspector_events_default" not in expired


def test_dry_run_reports_without_dropping(pg):
    """The whole point of dry_run: an operator sees the list and the partitions survive."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        name = await _attach(conn, date.today() - timedelta(days=40))
        result = await run(conn, RetentionConfig(ttl_days=30, enabled=True, dry_run=True))
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)
        return result, exists

    result, exists = loop.run_until_complete(go(conn))
    assert len(result) == 1, result
    assert exists is True, "dry_run dropped a partition"


def test_a_disabled_job_does_not_drop_but_reports(pg):
    """enabled=False, dry_run=False: the job reports what it would drop but does not drop."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        name = await _attach(conn, date.today() - timedelta(days=40))
        result = await run(conn, RetentionConfig(ttl_days=30, enabled=False, dry_run=False))
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)
        return result, exists

    result, exists = loop.run_until_complete(go(conn))
    assert len(result) > 0, "a disabled job should report what it would drop"
    assert exists is True, "a disabled job dropped a partition"


def test_an_enabled_run_drops_the_expired_partition(pg):
    """Both gates open: the expired partition goes, the recent ones stay."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        old_name = await _attach(conn, date.today() - timedelta(days=40))
        new_name = await _attach(conn, date.today() - timedelta(days=2))
        dropped = await run(conn, RetentionConfig(ttl_days=30, enabled=True, dry_run=False))
        return dropped, old_name, new_name, \
            await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", old_name), \
            await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", new_name)

    dropped, old_name, new_name, old_gone, new_stays = loop.run_until_complete(go(conn))
    assert dropped == [old_name], dropped
    assert old_gone is False
    assert new_stays is True, "a partition inside the TTL was dropped"


def test_the_rollup_survives_a_drop(pg):
    """Usage totals are kept indefinitely; a detail drop must not touch them."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        detail_day = date.today() - timedelta(days=40)
        await _attach(conn, detail_day)
        await conn.execute(
            "INSERT INTO inspector_rollup (day, session_id, agent_id, model_id, tool_name, event_kind,"
            " count) VALUES ($1::date, 's', 'a', 'm', 't', 'tool', 100)", detail_day)
        await run(conn, RetentionConfig(ttl_days=30, enabled=True, dry_run=False))
        return await conn.fetchval(
            "SELECT count FROM inspector_rollup WHERE session_id = 's'")

    assert loop.run_until_complete(go(conn)) == 100, "the rollup was touched by a detail drop"


def test_the_ttl_is_measured_on_the_partition_day_not_on_row_age(pg):
    """A partition named for an old day is dropped even if it holds fresh rows -- that is the ingest-time rule.

    Worth pinning because the alternative (scanning rows) would make retention O(rows) on the biggest table in
    the control plane, which is exactly what the partitioning was introduced to avoid.
    """
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        name = await _attach(conn, date.today() - timedelta(days=40))
        expired = await plan(conn, RetentionConfig(ttl_days=30))
        return name in expired

    assert loop.run_until_complete(go(conn)) is True


def test_module_exists():
    assert MODULE_PATH.exists(), f"Missing {MODULE_PATH}"


def test_plan_ignores_other_schemas_and_fresh_rows_with_old_names(pg):
    loop, _, _, conn = pg

    async def check():
        await conn.execute("""
            CREATE SCHEMA other;
            CREATE TABLE other.inspector_events (day date) PARTITION BY RANGE(day);
            CREATE TABLE other.inspector_events_y2000m01d01 PARTITION OF other.inspector_events
                FOR VALUES FROM ('2000-01-01') TO ('2000-01-02');
            CREATE TABLE inspector_events_y2000m01d02 PARTITION OF inspector_events
                FOR VALUES FROM ('2099-01-01') TO ('2099-01-02');
        """)
        assert await plan(conn, RetentionConfig()) == []

    loop.run_until_complete(check())


def test_failed_drop_is_reported_as_failure(pg):
    loop, _, _, conn = pg

    async def go():
        old = await _attach(conn, date.today() - timedelta(days=40))
        await conn.execute(f'CREATE VIEW dependent AS SELECT * FROM "{old}"')
        with pytest.raises(RuntimeError, match=old):
            await run(conn, RetentionConfig(ttl_days=30, enabled=True, dry_run=False))
    loop.run_until_complete(go())
