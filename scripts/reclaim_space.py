"""Space reclamation planning (issue #1070).

Records database and per-table sizes and PRINTS the ``pg_repack`` / ``VACUUM FULL`` commands an operator would
run. It never runs them: ``docs/specs/2026-12-05-control-plane-memory-design.md`` puts "executing reclamation"
and "running anything against the live database" out of scope for this tool, and a ``VACUUM FULL`` takes an
ACCESS EXCLUSIVE lock for as long as it runs -- that choice of window belongs to a person, not to a script.

So this tool measures and plans, and writes a before-record. There is deliberately no ``--execute``: an option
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
    LIMIT 50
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure database sizes and print the reclamation commands (never runs them)")
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument("--tables", nargs="*", help="Tables to plan for (default: every user table found)")
    parser.add_argument("--tool", choices=["pg_repack", "vacuum"], default="pg_repack")
    parser.add_argument("--json", action="store_true", help="Print the record as JSON")
    parser.add_argument("--output", help="Write the before-record JSON to this file")

    args = parser.parse_args(argv)

    async def run() -> dict[str, Any]:
        import asyncpg

        conn = await asyncpg.connect(args.dsn)
        try:
            before = await measure(conn)
        finally:
            await conn.close()

        tables = args.tables or [t["name"] for t in before["tables"]]
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            "tool": args.tool,
            "before": before,
            "commands": plan(tables, args.tool),
            # Always false: this tool plans only. Kept so a reader of an old record is not left guessing.
            "executed": False,
        }

    result = asyncio.run(run())

    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        if not args.json:
            print(f"Wrote record to {args.output}")

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Database size: {result['before']['database_size_bytes']:,} bytes")
        print("\nTop tables by size:")
        for table in result["before"]["tables"][:10]:
            print(f"  {table['name']}: {table['size_bytes']:,} bytes")
        print(f"\nCommands to run by hand ({len(result['commands'])}), with {args.tool}:")
        for cmd in result["commands"]:
            print(f"  {cmd}")
        print("\nNothing was executed. VACUUM FULL takes an ACCESS EXCLUSIVE lock while it runs;"
              "\npick the window yourself.")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
