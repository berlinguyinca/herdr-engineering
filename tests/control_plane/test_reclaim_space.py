"""Space reclamation tooling (issue #1070).

Real Postgres, no mocks. The tool's whole claim is that it measures and plans and runs nothing, so the tests
hold that: sizes come from a live database with a real bloat-shaped table, the printed commands are correct for
both tools, and there is no execution path to take.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
from pathlib import Path

import pytest

from scripts.reclaim_space import measure, plan

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "reclaim_space.py"


@pytest.fixture()
def pg():
    """A private Postgres carrying a table large enough to measure."""
    asyncpg = pytest.importorskip("asyncpg")
    from tests.control_plane._private_pg import private_postgres

    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")
        yield asyncpg, dsn


def test_measure_returns_sizes(pg):
    """Sizes come from the real catalog, not a stub: the database reports a size and the table appears."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("CREATE TABLE reclaim_probe (id SERIAL PRIMARY KEY, data TEXT)")
            await conn.execute(
                "INSERT INTO reclaim_probe (data) SELECT repeat('x', 400) FROM generate_series(1, 2000)"
            )
            return await measure(conn)
        finally:
            await conn.close()

    sizes = asyncio.run(go(*pg))
    assert sizes["database_size_bytes"] > 0
    names = {t["name"] for t in sizes["tables"]}
    assert "reclaim_probe" in names, (
        f"the table we just filled is missing from the report: {sorted(names)}"
    )
    probe = next(t for t in sizes["tables"] if t["name"] == "reclaim_probe")
    assert probe["size_bytes"] > 0


def test_measure_does_not_report_partitions_as_their_own_tables(pg):
    """pg_statio lists every partition; a hundred inspector_events_* rows would bury the tables that matter."""

    async def go(asyncpg, dsn):
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "CREATE TABLE reclaim_part (day DATE NOT NULL, n INT) PARTITION BY RANGE (day)"
            )
            await conn.execute(
                "CREATE TABLE reclaim_part_a PARTITION OF reclaim_part"
                " FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')"
            )
            await conn.execute(
                "CREATE TABLE reclaim_part_b PARTITION OF reclaim_part"
                " FOR VALUES FROM ('2026-02-01') TO ('2026-03-01')"
            )
            await conn.execute("INSERT INTO reclaim_part VALUES (DATE '2026-02-15', 1)")
            return await measure(conn)
        finally:
            await conn.close()

    tables = asyncio.run(go(*pg))["tables"]
    names = {t["name"] for t in tables}
    assert "reclaim_part" in names, f"the partitioned parent is missing: {sorted(names)}"
    assert next(t["size_bytes"] for t in tables if t["name"] == "reclaim_part") > 0
    assert len(tables) == len(names), "a table is reported more than once"


@pytest.mark.parametrize("tool", ["pg_repack", "vacuum"])
def test_plan_returns_one_command_per_table(tool):
    commands = plan(["table_a", "table_b"], tool)
    assert len(commands) == 2, commands
    assert "table_a" in commands[0] and "table_a" not in commands[1]
    assert "table_b" in commands[1] and "table_b" not in commands[0]


def test_vacuum_plan_says_vacuum_full_and_the_repack_plan_says_pg_repack():
    """The two tools are not interchangeable: VACUUM FULL takes ACCESS EXCLUSIVE, pg_repack does not."""
    assert plan(["t"], "vacuum")[0].startswith("VACUUM FULL")
    assert plan(["t"], "pg_repack")[0].startswith("pg_repack")


def test_an_unknown_tool_is_refused():
    with pytest.raises(ValueError):
        plan(["t"], "pg_vacuum")


def test_plan_quotes_an_identifier_that_could_be_misread():
    """Names reach a shell command line, so a mixed-case or odd name must survive quoting."""
    assert '"' in plan(["MixedCase"], "vacuum")[0]


def test_plan_needs_no_connection():
    """Pure by design: it is what makes 'prints commands, runs nothing' checkable rather than promised."""
    assert "conn" not in inspect.signature(plan).parameters
    assert plan(["t"], "vacuum")  # callable with no I/O at all


def test_the_parser_offers_no_execute_flag():
    """The tool must not offer to run reclamation. A --execute that ran nothing would be worse than none.

    The real parser main() builds is captured and interrogated, so this cannot pass on a parser the test made
    up. A text search would not do either: the module docstring discusses --execute to explain why it is absent.
    """

    import scripts.reclaim_space as rs

    built: list[argparse.ArgumentParser] = []
    real_init = argparse.ArgumentParser.__init__

    def spy_init(
        self, *a, **kw
    ):  # the parser is captured the moment main() builds it, before parse_args raises
        real_init(self, *a, **kw)
        built.append(self)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(argparse.ArgumentParser, "__init__", spy_init)
    try:
        with pytest.raises(SystemExit):
            rs.main(["--dsn", "x", "--execute"])
    finally:
        monkeypatch.undo()

    assert built, "main() never built a parser"
    offered = {a.dest for a in built[0]._actions}
    assert "execute" not in offered, f"the parser gained an execute option: {sorted(offered)}"
    # The capture must be main's own parser, not a lookalike: these are main's options.
    assert {"dsn", "tables", "tool"} <= offered, sorted(offered)


def test_the_record_written_by_main_says_executed_false(pg, tmp_path, monkeypatch):
    """End to end through main(): the JSON on disk records sizes, commands, and executed=false."""
    import json
    import sys

    asyncpg, dsn = pg
    monkeypatch.setitem(sys.modules, "asyncpg", asyncpg)
    from scripts.reclaim_space import main

    out = tmp_path / "record.json"
    assert (
        main(
            [
                "--dsn",
                dsn,
                "--tables",
                "some_table",
                "--tool",
                "vacuum",
                "--output",
                str(out),
                "--json",
            ]
        )
        == 0
    )
    record = json.loads(out.read_text())
    assert record["executed"] is False
    assert record["tool"] == "vacuum"
    assert record["commands"] == ['VACUUM FULL "some_table";']
    assert record["before"]["database_size_bytes"] > 0


def test_script_exists():
    assert SCRIPT_PATH.exists(), f"Missing {SCRIPT_PATH}"


def test_repack_preserves_sql_identifier_as_one_shell_word():
    import shlex

    name = 'Mix" $var'
    assert shlex.split(plan([name])[0]) == ["pg_repack", "--table", '"Mix"" $var"', "--no-order"]


def test_before_file_option_loads_prior_record(pg, tmp_path, capsys):
    import json

    from scripts.reclaim_space import main

    driver, dsn = pg
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    assert main(["--dsn", dsn, "--output", str(before), "--json"]) == 0
    original = json.loads(before.read_text())

    async def add_table():
        conn = await driver.connect(dsn)
        try:
            await conn.execute("CREATE TABLE measured AS SELECT generate_series(1,100) AS id")
        finally:
            await conn.close()

    asyncio.run(add_table())
    args = ["--dsn", dsn, "--before", str(before)]
    assert main([*args, "--output", str(after)]) == 0
    record = json.loads(after.read_text())
    assert record["before"] == original["before"]
    assert record["delta"]["tables"]["measured"] > 0
    assert (
        record["delta"]["database_size_bytes"]
        == record["after"]["database_size_bytes"] - record["before"]["database_size_bytes"]
    )
    assert record["executed"] is False
    assert "Delta:" in capsys.readouterr().out
    assert main([*args, "--output", str(before)]) == 1
    assert json.loads(before.read_text()) == original
    original["before"]["database_name"] = "different"
    before.write_text(json.dumps(original))
    assert main(args) == 1


@pytest.mark.parametrize(
    "raw", ["null", "{", "[]", '{"before":{"database_name":"postgres","tables":[]}}']
)
def test_rejects_incomplete_before_records(tmp_path, raw):
    from scripts.reclaim_space import main

    src = tmp_path / "incomplete.json"
    src.write_text(raw)
    assert main(["--dsn", "unused", "--before", str(src)]) == 1
