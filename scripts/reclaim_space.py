"""Space reclamation planning (issue #1070).

Records database and per-table sizes and PRINTS the ``pg_repack`` / ``VACUUM FULL`` commands an operator would
run. It never runs them: ``docs/specs/2026-12-05-control-plane-memory-design.md`` puts "executing reclamation"
and "running anything against the live database" out of scope for this tool, and a ``VACUUM FULL`` takes an
ACCESS EXCLUSIVE lock for as long as it runs -- that choice of window belongs to a person, not to a script.

Measure before maintenance, then compare using --before FILE after the operator finishes. There is deliberately no ``--execute``: an option
that promised to run reclamation while running nothing would put ``executed: true`` in the JSON record for work
that never happened, which is worse than not offering it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: pg_statio_user_tables lists every partition as its own row. Roll them into one number per partitioned table
#: so the report does not show a hundred ``inspector_events_*`` rows and hide the tables that matter.
_MEASURE_SQL = """
    SELECT c.relname AS name, CASE WHEN c.relkind = 'p' THEN
        (SELECT sum(pg_total_relation_size(part.relid)) FROM pg_partition_tree(c.oid) part WHERE part.isleaf)
        ELSE pg_total_relation_size(c.oid) END AS size_bytes
    FROM pg_catalog.pg_class c
    WHERE c.relkind IN ('r', 'p')
      AND c.relnamespace = 'public'::regnamespace
      AND NOT c.relispartition
    ORDER BY size_bytes DESC NULLS LAST
"""


_QUOTE = '"{}"'.format


def _quote_ident(name: str) -> str:
    """Double-quote a SQL identifier for the printed command, doubling any embedded quote."""
    return _QUOTE(name.replace('"', '""'))


async def measure(conn) -> dict[str, Any]:
    """Measure the current database and its user tables. Returns sizes in bytes."""
    db_size = await conn.fetchval("SELECT pg_database_size(current_database())")
    rows = await conn.fetch(_MEASURE_SQL)
    return {
        "database_size_bytes": int(db_size),
        "tables": [{"name": r["name"], "size_bytes": int(r["size_bytes"] or 0)} for r in rows],
    }


def plan(tables: list[str], tool: str = "pg_repack") -> list[str]:
    """The commands an operator would run for ``tables``. Pure: no connection, nothing executed.

    ``tool`` is ``pg_repack`` (online, needs the extension and the external binary) or ``vacuum``
    (``VACUUM FULL``, built in, rewrites the table under an ACCESS EXCLUSIVE lock).
    """
    if tool == "pg_repack":
        return [f"pg_repack --table {shlex.quote(_quote_ident(t))} --no-order" for t in tables]
    if tool == "vacuum":
        return [f"VACUUM FULL {_quote_ident(t)};" for t in tables]
    raise ValueError(f"Unknown tool: {tool!r}; expected 'pg_repack' or 'vacuum'")


def _read_before(path: Path) -> dict[str, Any]:
    record = json.loads(path.read_text(encoding="utf-8"))["before"]

    def valid_size(value):
        return type(value) is int and value >= 0

    if not (
        isinstance(record["database_name"], str)
        and record["database_name"]
        and valid_size(record["database_size_bytes"])
        and isinstance(record["tables"], list)
    ):
        raise ValueError("invalid database measurement")
    seen = set()
    for row in record["tables"]:
        if (
            not isinstance(row["name"], str)
            or not row["name"]
            or row["name"] in seen
            or not valid_size(row["size_bytes"])
        ):
            raise ValueError("invalid table measurement")
        seen.add(row["name"])
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure database sizes and print the reclamation commands (never runs them)"
    )
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument(
        "--tables", nargs="*", help="Tables to plan for (default: every user table found)"
    )
    parser.add_argument("--tool", choices=["pg_repack", "vacuum"], default="pg_repack")
    parser.add_argument("--json", action="store_true", help="Print the record as JSON")
    parser.add_argument("--output", help="Write the record JSON to this file")
    parser.add_argument(
        "--before",
        help="Earlier JSON measurement from the same database. Use the same server and database name.",
    )

    args = parser.parse_args(argv)

    prior = None
    if args.before:
        try:
            prior = _read_before(Path(args.before))
            if (
                args.output
                and Path(args.output).exists()
                and Path(args.output).samefile(args.before)
            ):
                raise ValueError("cannot overwrite the baseline")
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            print("Invalid before record or conflicting output path", file=sys.stderr)
            return 1

    async def run() -> dict[str, Any]:
        import asyncpg

        conn = await asyncpg.connect(args.dsn)
        try:
            current = await measure(conn)
            current["database_name"] = await conn.fetchval("SELECT current_database()")
            return current
        finally:
            await conn.close()

    current = asyncio.run(run())
    tables = args.tables or [t["name"] for t in current["tables"]]
    result = {
        "timestamp": datetime.now(UTC).isoformat(),
        "tool": args.tool,
        "before": prior or current,
        "commands": plan(tables, args.tool),
        "executed": False,
    }
    if prior:
        if prior["database_name"] != current["database_name"]:
            print("Database names differ. Refusing comparison.", file=sys.stderr)
            return 1
        old = {r["name"]: r["size_bytes"] for r in prior["tables"]}
        new = {r["name"]: r["size_bytes"] for r in current["tables"]}
        result["after"] = current
        result["delta"] = {
            "database_size_bytes": current["database_size_bytes"] - prior["database_size_bytes"],
            "tables": {k: new.get(k, 0) - old.get(k, 0) for k in sorted(old.keys() | new.keys())},
        }

    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        if not args.json:
            print(f"Wrote record to {args.output}")

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if "after" in result:
            # Paired comparison mode.
            print(f"Before: {result['before']['database_size_bytes']:,} bytes")
            print(f"After:  {result['after']['database_size_bytes']:,} bytes")
            delta = result["delta"]["database_size_bytes"]
            sign = "+" if delta >= 0 else "-"
            print(f"Delta:  {sign}{abs(delta):,} bytes")
            print("\nTop tables by size (after):")
            for table in result["after"]["tables"][:10]:
                print(f"  {table['name']}: {table['size_bytes']:,} bytes")
        else:
            # Single measurement mode (original behavior).
            print(f"Database size: {result['before']['database_size_bytes']:,} bytes")
            print("\nTop tables by size:")
            for table in result["before"]["tables"][:10]:
                print(f"  {table['name']}: {table['size_bytes']:,} bytes")
        print(f"\nCommands to run by hand ({len(result['commands'])}), with {args.tool}:")
        for cmd in result["commands"]:
            print(f"  {cmd}")
        print(
            "\nNothing was executed. VACUUM FULL takes an ACCESS EXCLUSIVE lock while it runs;"
            "\npick the window yourself."
        )

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
