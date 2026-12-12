"""Startup warning while the retired assistant_app_* tables still hold stored Google credentials. Real Postgres only
(HERDR_E2E_PG_DSN, a throwaway database), like the other database tests."""
import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest

from herdr_engineering import cli

DSN = os.environ.get("HERDR_E2E_PG_DSN")
_LOOP = asyncio.new_event_loop()
MIGRATIONS = Path(__file__).parents[1] / "deploy" / "control-plane" / "migrations"
pytestmark = pytest.mark.skipif(not DSN, reason="HERDR_E2E_PG_DSN required")


@pytest.fixture
def schema_dsn():
    import asyncpg

    schema = "atw_" + uuid4().hex

    async def setup():
        admin = await asyncpg.connect(DSN)
        await admin.execute(f"CREATE SCHEMA {schema}")
        conn = await asyncpg.connect(DSN, server_settings={"search_path": schema})
        await conn.execute((MIGRATIONS / "0043_assistant_apps.sql").read_text())
        return admin, conn

    admin, conn = _LOOP.run_until_complete(setup())
    sep = "&" if "?" in DSN else "?"
    try:
        yield f"{DSN}{sep}search_path={schema}", conn
    finally:
        async def teardown():
            await conn.close()
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
            await admin.close()
        _LOOP.run_until_complete(teardown())


def test_empty_tables_print_nothing(schema_dsn, capsys):
    dsn, _ = schema_dsn
    cli._warn_unrevoked_assistant_tokens(dsn)
    assert capsys.readouterr().err == ""


def test_stored_refresh_tokens_print_one_line_to_stderr(schema_dsn, capsys):
    dsn, conn = schema_dsn
    _LOOP.run_until_complete(conn.execute("INSERT INTO assistant_app_connections(tenant_id,user_id,provider,token_ct) "
                             "VALUES('t','u','google','sealed')"))
    cli._warn_unrevoked_assistant_tokens(dsn)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("herdr-eng: assistant_app_* tables still hold")
    assert "revoke" in lines[0]


def test_a_database_without_the_tables_prints_nothing(capsys):
    import asyncpg

    async def bare():
        admin = await asyncpg.connect(DSN)
        schema = "atw_" + uuid4().hex
        await admin.execute(f"CREATE SCHEMA {schema}")
        return admin, schema
    admin, schema = _LOOP.run_until_complete(bare())
    try:
        cli._warn_unrevoked_assistant_tokens(f"{DSN}{'&' if '?' in DSN else '?'}search_path={schema}")
    finally:
        _LOOP.run_until_complete(admin.execute(f"DROP SCHEMA {schema} CASCADE"))
    assert capsys.readouterr().err == ""
