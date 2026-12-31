"""The held-back SQL that drops the retired tables, run through the real Migrator on a private Postgres."""
import asyncio
import re
import shutil
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from tests.control_plane._private_pg import private_postgres

asyncpg = pytest.importorskip("asyncpg")
ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "deploy/control-plane/migrations"
DROP = ROOT / "deploy/control-plane/manual/drop_retired_tables.sql"
NAME = "9999_drop_retired_tables.sql"
RETIRED = ("missions", "mission_events", "mission_stage_runs")
SQL_USE = re.compile(rf"\b(FROM|INTO|UPDATE|JOIN|TRUNCATE|TABLE)\s+({'|'.join(RETIRED)})\b", re.I)


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """A server whose database has every shipped migration; each test works on its own copy of it."""
    folder = tmp_path_factory.mktemp("drop") / "migrations"
    shutil.copytree(MIGRATIONS, folder)
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("PostgreSQL server binaries are required")

        async def prepare():
            conn = await asyncpg.connect(dsn)
            try:
                await Migrator(conn).apply(str(folder))
            finally:
                await conn.close()

        asyncio.run(prepare())
        shutil.copy(DROP, folder / NAME)
        yield dsn, folder


def on_a_copy(migrated, name, body):
    """Run ``body(conn, folder)`` on a fresh copy of the migrated database; ``folder`` now also holds the drop."""
    dsn, folder = migrated

    async def go():
        admin = await asyncpg.connect(dsn.replace("/postgres?", "/template1?"))
        try:
            await admin.execute(f"CREATE DATABASE {name} TEMPLATE postgres")
        finally:
            await admin.close()
        conn = await asyncpg.connect(dsn.replace("/postgres?", f"/{name}?"))
        try:
            await body(conn, folder)
        finally:
            await conn.close()

    asyncio.run(go())


async def existing(conn):
    return [t for t in RETIRED if await conn.fetchval("SELECT to_regclass($1)", t) is not None]


def test_the_tables_stay_until_the_file_is_moved_and_the_drop_keeps_other_rows(migrated):
    async def body(conn, folder):
        assert await existing(conn) == list(RETIRED)      # the shipped migrations do not drop them yet
        await conn.execute("INSERT INTO missions (mission_id, title) VALUES ('old', 'old')")
        await conn.execute("INSERT INTO hosts (host_id, hostname) VALUES ('h', 'h')")
        await conn.execute("INSERT INTO sessions (session_id, host_id, mission_id) VALUES ('s', 'h', 'old')")
        assert await Migrator(conn).apply(str(folder)) == [NAME]
        assert await existing(conn) == []
        assert await conn.fetchval("SELECT mission_id FROM sessions WHERE session_id = 's'") == "old"
        await conn.execute(DROP.read_text())              # a second run changes nothing

    on_a_copy(migrated, "keeps_rows", body)


def test_an_unknown_reference_stops_the_drop_and_changes_nothing(migrated):
    async def body(conn, folder):
        await conn.execute("CREATE TABLE local_extra (mission_id text REFERENCES missions(mission_id))")
        before = await conn.fetchval("SELECT count(*) FROM pg_constraint WHERE contype = 'f'")
        with pytest.raises(asyncpg.DependentObjectsStillExistError):
            await Migrator(conn).apply(str(folder))
        assert await existing(conn) == list(RETIRED)
        assert await conn.fetchval("SELECT count(*) FROM pg_constraint WHERE contype = 'f'") == before

    on_a_copy(migrated, "unknown_reference", body)


def test_no_code_queries_the_retired_tables():
    used = [f"{path.relative_to(ROOT)}:{n}" for folder in ("herdr_engineering", "herdr_artifact_host", "scripts")
            for path in (ROOT / folder).rglob("*.py")
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if SQL_USE.search(line)]
    assert not used
