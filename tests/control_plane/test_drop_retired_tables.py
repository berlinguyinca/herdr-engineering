"""The migration that drops the retired tables, run through the real Migrator on a private Postgres."""
import ast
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
NAME = "0082_drop_retired_tables.sql"
DROP = MIGRATIONS / NAME
RETIRED = ("missions", "mission_events", "mission_stage_runs")
SQL_USE = re.compile(
    rf"""\b(?:FROM|INTO|UPDATE|JOIN|TRUNCATE|TABLE)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:ONLY\s+)?
         (?:"?(?:\w+|\{{\}})"?\s*\.\s*)?"?(?:{'|'.join(RETIRED)})\b""", re.I | re.X)


def retired_queries(source):
    """Line numbers of the string literals in ``source`` that name a retired table right after an SQL keyword.

    Comments are not strings, so they never count. A placeholder of an f-string is kept as ``{}``. Not found: a retired
    table later in a comma list, a query joined with ``+``, and a table name that is filled in from a variable.
    """
    tree = ast.parse(source)
    parts = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in parts:
            text = node.value
        else:
            continue
        if SQL_USE.search(text):
            found.append(node.lineno)
    return found


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """A server whose database has every migration before the drop; each test works on its own copy of it."""
    folder = tmp_path_factory.mktemp("drop") / "migrations"
    folder.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if migration.name < NAME:
            shutil.copy(migration, folder)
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


def test_drop_removes_retired_tables_and_preserves_session_references(migrated):
    async def body(conn, folder):
        assert await existing(conn) == list(RETIRED)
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


@pytest.mark.parametrize("source", [
    'q = "SELECT * FROM missions"',
    'q = "select 1 from public.missions"',
    """q = 'DELETE FROM "missions"'""",
    """q = 'SELECT 1 FROM "public"."mission_events"'""",
    'q = """SELECT *\n  FROM\n    missions"""',
    'q = ("INSERT INTO "\n     "mission_events (a) VALUES (1)")',
    'q = "DROP TABLE IF EXISTS missions"',
    'q = "CREATE TABLE IF NOT EXISTS mission_stage_runs (a int)"',
    'q = f"SELECT {cols} FROM missions WHERE a = 1"',
    'q = f"SELECT 1 FROM {schema}.missions"',
    """q = f'SELECT 1 FROM "{schema}".missions'""",
])
def test_the_scan_finds_the_usual_ways_to_write_a_query(source):
    assert retired_queries(source) == [1]


@pytest.mark.parametrize("source", [
    "# SELECT * FROM missions",
    'q = "SELECT mission_id FROM sessions"',
    'q = "SELECT * FROM missions_archive"',
    'q = f"SELECT * FROM {table}"',
])
def test_the_scan_ignores_everything_else(source):
    assert retired_queries(source) == []


def test_no_code_queries_the_retired_tables():
    used = [f"{path.relative_to(ROOT)}:{n}" for folder in ("herdr_engineering", "herdr_artifact_host", "scripts")
            for path in (ROOT / folder).rglob("*.py") for n in retired_queries(path.read_text(encoding="utf-8"))]
    assert not used
