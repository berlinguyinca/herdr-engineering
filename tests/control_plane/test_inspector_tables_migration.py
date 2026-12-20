"""Migration 0057: inspector telemetry tables (W1, issue #1044).

Applied through the real ``Migrator`` against a private Postgres, so this exercises the shipping path rather
than a copy of the DDL. The migration is additive: it creates ``inspector_events`` (day-partitioned on ingest
time), ``inspector_rollup`` and ``rollup_seen``, and must not touch ``fabric_events``.
"""
from __future__ import annotations

import asyncio
import shutil
from datetime import date
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from tests.control_plane._private_pg import private_postgres

MIGRATION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"
NAME = "0057_inspector_telemetry_tables.sql"


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres and the migration directory to apply.

    Only 0057 is present: the shipping directory holds 59 files across unrelated domains, and this migration is
    self-contained. The file is copied byte-for-byte, so the DDL under test is the DDL that ships.
    """
    asyncpg = pytest.importorskip("asyncpg")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    shutil.copyfile(MIGRATION_DIR / NAME, migrations / NAME)
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")
        yield asyncpg, dsn, migrations


def test_migration_creates_the_three_tables_and_partitions_them(pg):
    """The tables exist, inspector_events really is partitioned, and it has today's partition."""

    async def go(asyncpg, dsn, migrations):
        conn = await asyncpg.connect(dsn)
        try:
            applied = await Migrator(conn).apply(str(migrations))
            tables = {r["table_name"] for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
            relkind = await conn.fetchval(
                "SELECT relkind::text FROM pg_class WHERE relname = 'inspector_events'")
            partitions = await conn.fetchval(
                "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                " WHERE i.inhparent = to_regclass('inspector_events')")
            today = await conn.fetchval(
                "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                " WHERE i.inhparent = to_regclass('inspector_events')"
                "   AND c.relname = 'inspector_events_y' || TO_CHAR(CURRENT_DATE, 'YYYY') || 'm'"
                "     || TO_CHAR(CURRENT_DATE, 'MM') || 'd' || TO_CHAR(CURRENT_DATE, 'DD')")
            has_default = await conn.fetchval(
                "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                " WHERE i.inhparent = to_regclass('inspector_events') AND c.relname LIKE '%default%'")
            return applied, tables, relkind, partitions, today, has_default
        finally:
            await conn.close()

    asyncpg, dsn, migrations = pg
    applied, tables, relkind, partitions, today, has_default = asyncio.run(go(asyncpg, dsn, migrations))

    assert NAME in applied
    assert {"inspector_events", "inspector_rollup", "rollup_seen"} <= tables, tables
    assert relkind == "p", f"inspector_events must be partitioned, relkind is {relkind!r}"
    assert partitions >= 1
    assert today == 1, "today's partition is missing, so the first write of the day has nowhere to go"
    assert has_default == 1, (
        "a DEFAULT partition is required: without it an event outside every created range is rejected, and a "
        "worker that falls behind days_ahead loses writes rather than storage")


def test_migration_is_idempotent(pg):
    """Applying it twice succeeds and does not re-apply; the tables survive the second pass."""

    async def go(asyncpg, dsn, migrations):
        conn = await asyncpg.connect(dsn)
        try:
            first = await Migrator(conn).apply(str(migrations))
            second = await Migrator(conn).apply(str(migrations))
            exists = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_name = 'inspector_events')")
            partitions = await conn.fetchval(
                "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                " WHERE i.inhparent = to_regclass('inspector_events')")
            return first, second, exists, partitions
        finally:
            await conn.close()

    asyncpg, dsn, migrations = pg
    first, second, exists, partitions = asyncio.run(go(asyncpg, dsn, migrations))
    assert NAME in first
    assert NAME not in second, "an already-applied migration must not run again"
    assert exists
    assert partitions >= 1, "the second pass dropped or failed to keep the partitions"


def test_migration_is_additive_and_leaves_fabric_events_alone(pg):
    """The design says additive only. A pre-existing fabric_events must come through unchanged."""

    async def go(asyncpg, dsn, migrations):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "CREATE TABLE fabric_events ("
                "  event_id UUID PRIMARY KEY, entity_type TEXT, ingest_time TIMESTAMPTZ DEFAULT NOW())")
            before = await conn.fetch(
                "SELECT column_name, data_type FROM information_schema.columns"
                " WHERE table_name = 'fabric_events' ORDER BY ordinal_position")
            await Migrator(conn).apply(str(migrations))
            after = await conn.fetch(
                "SELECT column_name, data_type FROM information_schema.columns"
                " WHERE table_name = 'fabric_events' ORDER BY ordinal_position")
            return [(r["column_name"], r["data_type"]) for r in before], \
                   [(r["column_name"], r["data_type"]) for r in after]
        finally:
            await conn.close()

    asyncpg, dsn, migrations = pg
    before, after = asyncio.run(go(asyncpg, dsn, migrations))
    assert before, "no fabric_events to compare, so the test would prove nothing"
    assert before == after, f"the migration altered fabric_events: {before} -> {after}"


def test_migration_has_no_own_transaction_block():
    """Migrator wraps every file in BEGIN/COMMIT; a nested COMMIT would end it early and break atomicity."""
    sql = (MIGRATION_DIR / NAME).read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    for keyword in ("BEGIN", "COMMIT", "ROLLBACK"):
        assert not any(line.strip() == f"{keyword};" for line in body.splitlines()), (
            f"migration {NAME} issues a bare {keyword}; the Migrator already owns the transaction (db.py)")


def test_migration_seeds_a_month_of_partitions_and_a_default():
    """Seven days of partitions is not a retention story: a worker that stalls for a week loses writes.

    The seed range is a named constant so the number is reviewable in one place, and the DEFAULT partition
    covers anything past it.
    """
    sql = (MIGRATION_DIR / NAME).read_text()
    assert "days_ahead CONSTANT INTEGER := 30" in sql, "the seed range must be a named constant of at least 30 days"
    assert "PARTITION OF inspector_events DEFAULT" in sql, "no DEFAULT partition"


def test_the_migration_and_ensure_partitions_agree_on_the_name_shape():
    """Migration 0057 and fabric_partitioning must derive the same partition name.

    If they disagree, ensure_partitions creates partitions the migration never made -- or duplicates them under
    a different spelling -- and the two paths fight. Both build the name from a date, so the shape is asserted
    by rendering it, not by grepping for source text that a fix can legitimately reword.
    """
    from herdr_engineering.control_plane.fabric_partitioning import _PARTITION_NAME_RE

    day = date(2026, 12, 17)
    migration_name = ("inspector_events_y" + day.strftime("%Y") + "m" + day.strftime("%m")
                      + "d" + day.strftime("%d"))
    assert _PARTITION_NAME_RE.fullmatch(migration_name), (
        f"ensure_partitions would reject the name the migration derives: {migration_name}")

    # The migration's own SQL must use the same concatenation, spelled the same way.
    sql = (MIGRATION_DIR / NAME).read_text()
    assert "inspector_events_y" in sql
    assert "TO_CHAR(part_start, 'YYYY')" in sql and "TO_CHAR(part_start, 'MM')" in sql


def test_nested_and_trailing_comments_are_empty():
    from herdr_engineering.control_plane.db import _has_executable_sql
    assert not _has_executable_sql("/* a /* nested */ comment */; -- end")
    assert _has_executable_sql("/* comment */ SELECT '/*';")
    assert _has_executable_sql("/* malformed")
