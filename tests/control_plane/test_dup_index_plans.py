"""Redundant actor-event index detection (issue #1069).

Real Postgres, real catalog. The script reports and never drops, so the tests cover both halves: what it
reports on a database shaped like the real one, and what it leaves alone.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scripts.check_index_plans import PROTECTED_INDEX, index_report, redundant_indexes

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "control-plane"
    / "migrations"
    / "0059_drop_duplicate_actor_event_indexes.sql"
)

#: The real key migration 0005 creates: an expression on the actor JSONB plus event_id.
UNIQUE_SQL = (
    "CREATE UNIQUE INDEX uq_fabric_events_actor_event_id ON fabric_events"
    " ((COALESCE(actor ->> 'id', '')), event_id)"
)


@pytest.fixture()
def pg():
    asyncpg = pytest.importorskip("asyncpg")
    from tests.control_plane._private_pg import private_postgres

    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")
        yield asyncpg, dsn


def _fabric_events_sql(extra: list[str]) -> str:
    """A fabric_events shaped like the migrated one: actor JSONB, event_id, and the caller's extra indexes."""
    base = (
        "CREATE TABLE fabric_events (id SERIAL PRIMARY KEY, actor JSONB, event_id TEXT,"
        " created_at TIMESTAMPTZ DEFAULT now())"
    )
    # Semicolons are required: asyncpg.execute() uses the extended query protocol, which accepts only one
    # statement per call unless they are separated explicitly.
    sep = ";" + "\n"
    return sep.join([base, UNIQUE_SQL, *extra]) + sep


def test_a_plain_duplicate_of_the_unique_key_is_reported(pg):
    """A non-unique index over the same columns is redundant and is reported."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX fe_actor_event_idx ON fabric_events ((COALESCE(actor ->> 'id', '')), event_id)",
                    ]
                )
            )
            return await redundant_indexes(conn)
        finally:
            await conn.close()

    assert asyncio.run(go(*pg)) == ["fe_actor_event_idx"]


def test_no_duplicates_means_an_empty_report(pg):
    """The clean case must report nothing, or every run would tell the operator to drop something."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(_fabric_events_sql([]))
            return await redundant_indexes(conn)
        finally:
            await conn.close()

    assert asyncio.run(go(*pg)) == []


def test_an_index_on_different_columns_is_not_reported(pg):
    """The false positive the name-matching approach would make.

    An index on (actor_id, created_at) is not a duplicate of the unique (actor, event_id) key: a query
    filtering actor plus a time range needs it. Flagging it would put a DROP in front of the operator that
    would slow the control plane down.
    """

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX fe_actor_created_idx ON fabric_events (actor, created_at)",
                        "CREATE INDEX fe_event_id_idx ON fabric_events (event_id)",
                        "CREATE INDEX fe_created_idx ON fabric_events (created_at)",
                    ]
                )
            )
            return await redundant_indexes(conn)
        finally:
            await conn.close()

    assert asyncio.run(go(*pg)) == []


def test_the_protected_unique_index_is_never_reported(pg):
    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX fe_dup1 ON fabric_events ((COALESCE(actor ->> 'id', '')), event_id)",
                    ]
                )
            )
            report = await index_report(conn)
            return report, [i["name"] for i in report["indexes"]]
        finally:
            await conn.close()

    report, names = asyncio.run(go(*pg))
    assert PROTECTED_INDEX in names
    protected = next(i for i in report["indexes"] if i["name"] == PROTECTED_INDEX)
    assert protected["unique"] is True
    assert protected["redundant"] is False, (
        "the unique index migration 0005 created must not be droppable"
    )


def test_the_report_names_the_columns_so_the_operator_can_judge(pg):
    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX fe_dup2 ON fabric_events ((COALESCE(actor ->> 'id', '')), event_id)",
                    ]
                )
            )
            return await index_report(conn)
        finally:
            await conn.close()

    report = asyncio.run(go(*pg))
    dup = next(i for i in report["indexes"] if i["name"] == "fe_dup2")
    assert dup["redundant"] is True
    assert dup["key_columns"] == ["<expression>", "event_id"], (
        "the expression key column must survive, or the unique key looks like plain (event_id)"
    )
    assert dup["unique"] is False


def test_the_migration_exists_and_drops_nothing_on_its_own():
    """0059 ships commented-out DROPs: the operator acts on them after reading this report."""
    assert MIGRATION_PATH.exists(), f"Missing {MIGRATION_PATH}"
    sql = MIGRATION_PATH.read_text()
    drops = [
        line
        for line in sql.splitlines()
        if "DROP INDEX" in line.upper() and not line.strip().startswith("--")
    ]
    assert drops == [], f"0059 drops an index without operator action: {drops}"


def test_the_script_has_no_drop_path():
    """Reporting only. A tool that dropped indexes itself would be the wrong shape for this change."""
    from pathlib import Path

    import scripts.check_index_plans as m

    source = Path(m.__file__).read_text()
    code = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith(("#", '"', "'"))
    )
    assert "DROP INDEX" not in code.upper(), "the script itself must never issue DROP INDEX"
    assert "conn.execute(" not in code, "the script only reads the catalogue"


def test_distinct_expressions_predicates_and_covering_indexes_are_protected(pg):
    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX different_expr ON fabric_events ((actor ->> 'name'), event_id)",
                        "CREATE UNIQUE INDEX limited ON fabric_events(event_id) WHERE actor IS NULL",
                        "CREATE INDEX full_idx ON fabric_events(event_id)",
                        "CREATE INDEX with_payload ON fabric_events(id) INCLUDE (created_at)",
                        "CREATE INDEX extended ON fabric_events(id, created_at)",
                        "CREATE INDEX duplicate ON fabric_events(id)",
                    ]
                )
            )
            return await redundant_indexes(conn)
        finally:
            await conn.close()

    assert asyncio.run(go(*pg)) == ["duplicate"]


def test_manual_cutover_compares_real_plans_and_preserves_other_indexes(pg):
    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            names = ["fabric_events_actor_event_idx", "fabric_events_actor_event_id_idx"]
            await conn.execute(
                _fabric_events_sql(
                    [
                        f"CREATE INDEX {name} ON fabric_events ((COALESCE(actor ->> 'id', '')), event_id)"
                        for name in names
                    ]
                    + ["CREATE INDEX keep_created ON fabric_events(created_at)"]
                )
            )
            await conn.execute("""INSERT INTO fabric_events(actor,event_id)
                SELECT jsonb_build_object('id', n%5), 'event-'||n FROM generate_series(1,5000) n;
                ANALYZE fabric_events""")
            assert set(await redundant_indexes(conn)) == set(names)
            before = await index_report(conn)
            assert set(before["plans"]) == {"lookup", "actor_page"}
            assert all(r["indexes"] for r in before["plans"].values())
            sql = (MIGRATION_PATH.parents[1] / "manual" / MIGRATION_PATH.name).read_text()
            await conn.execute(sql)
            await conn.execute(sql)
            after = await index_report(conn)
            assert all(r["uses_protected"] for r in after["plans"].values())
            assert {i["name"] for i in after["indexes"]} == {
                PROTECTED_INDEX,
                "keep_created",
                "fabric_events_pkey",
            }
            assert await redundant_indexes(conn) == []
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    "INSERT INTO fabric_events(actor,event_id) VALUES ('{\"id\":1}', 'event-1')"
                )
        finally:
            await conn.close()

    asyncio.run(go(*pg))


def test_manual_cutover_rejects_name_collision(pg):
    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    [
                        "CREATE INDEX fabric_events_actor_event_idx ON fabric_events (event_id,created_at)",
                    ]
                )
            )
            await conn.execute(
                (MIGRATION_PATH.parents[1] / "manual" / MIGRATION_PATH.name).read_text()
            )
            assert await conn.fetchval(
                "SELECT to_regclass('fabric_events_actor_event_idx') IS NOT NULL"
            )
        finally:
            await conn.close()

    asyncio.run(go(*pg))


def test_rehearsal_prints_both_plans(pg, capsys):
    from scripts.check_index_plans import main

    asyncpg, dsn = pg

    async def setup():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(_fabric_events_sql([]))
        finally:
            await conn.close()

    asyncio.run(setup())
    assert main(["--dsn", dsn, "--after-dsn", dsn]) == 0
    output = capsys.readouterr().out
    assert "before lookup" in output and "after actor_page" in output
    assert "uses_protected=True" in output


def test_deployed_covering_indexes_survive_and_can_serve_both_probes(pg):
    from herdr_engineering.control_plane.db import Migrator

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await Migrator(conn).apply(str(MIGRATION_PATH.parent))
            await conn.execute("""CREATE INDEX fabric_events_actor_event_idx ON fabric_events
                    ((COALESCE(actor ->> 'id', '')), event_id);
                INSERT INTO fabric_events(actor,event_id,entity_type,event_type,sequence,source_timestamp)
                SELECT jsonb_build_object('id',n%5),'event-'||n,'session','SessionCreated',n,now()
                FROM generate_series(1,5000) n""")
            await conn.execute("VACUUM ANALYZE fabric_events")
            sql = (MIGRATION_PATH.parents[1] / "manual" / MIGRATION_PATH.name).read_text()
            await conn.execute(sql)
            report = await index_report(conn)
            names = {i["name"] for i in report["indexes"]}
            assert {
                "idx_fabric_events_recovery_instance",
                "idx_fabric_events_recovery_identity",
                PROTECTED_INDEX,
            } <= names
            assert "fabric_events_actor_event_idx" not in names
            assert all(plan["uses_actor_key"] for plan in report["plans"].values())
        finally:
            await conn.close()

    asyncio.run(go(*pg))


def test_missing_unique_refuses_removal_and_comparison(pg, capsys):
    from scripts.check_index_plans import main

    asyncpg, dsn = pg

    async def setup():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                _fabric_events_sql(
                    ["ALTER INDEX uq_fabric_events_actor_event_id RENAME TO original"]
                )
            )
            with pytest.raises(asyncpg.RaiseError, match="missing valid"):
                await conn.execute(
                    (MIGRATION_PATH.parents[1] / "manual" / MIGRATION_PATH.name).read_text()
                )
        finally:
            await conn.close()

    asyncio.run(setup())
    assert main(["--dsn", dsn, "--after-dsn", dsn]) == 1
    with pytest.raises(SystemExit) as exc:
        main(["--dsn", dsn, "--table", "other", "--after-dsn", dsn])
    assert exc.value.code == 2
    assert "fabric_events" in capsys.readouterr().err
