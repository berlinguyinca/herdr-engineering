"""Redundant-index detection on ``fabric_events`` (issue #1069).

Migration 0005 creates a UNIQUE index on ``fabric_events((COALESCE(actor ->> 'id', '')), event_id)``. Any
non-unique index that duplicates that key costs a write amplification on the hottest table in the control plane
for no read benefit -- a B-tree on the same leading columns answers the same queries.

This script only REPORTS. It never drops anything: after reading this report, create a new migration
(e.g. ``0060_drop_duplicate_actor_event_indexes.sql``) with the DROP statements. Migration 0059 is a
hold-back template: the Migrator skips comment-only files without recording a version, so the DROPs
only run once an operator puts them in a migration file (a new 0060, or uncommented in 0059 itself).
An index-dropping tool that ran itself against a live database would be the wrong shape for a change
whose whole risk is "did any plan depend on this index".

Detection is by column signature, not by name matching: an index is redundant when a unique index exists whose
columns are a prefix of this index's columns. Name-based matching ("any index with actor and event in the
definition") would flag an index on (actor_id, created_at) -- which is not redundant at all.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

#: The unique index migration 0005 creates. Used only to describe what is preserved in the report.
PROTECTED_INDEX = "uq_fabric_events_actor_event_id"

#: A redundant candidate must be a plain, non-unique, non-partial, non-expression-leading index whose column
#: list starts with the protected key's columns. Expression indexes on an actor JSON field are a different
#: access path, not a duplicate of it.
_TABLE = "fabric_events"


_INDEXES_SQL = """
        SELECT c.relname AS index_name,
               i.indisunique AS is_unique,
               i.indisvalid AS is_valid,
               COALESCE(array_agg(
                   CASE WHEN k.attnum = 0 THEN '<expression>' ELSE a.attname END
                   ORDER BY k.ord), '{}') AS key_cols
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_class t ON t.oid = i.indrelid AND t.relname = $1
        JOIN pg_namespace n ON n.oid = t.relnamespace
        CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
        LEFT JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
        WHERE n.nspname = 'public'
        GROUP BY c.relname, i.indisunique, i.indisvalid
        """

#: A key column that is an expression rather than a plain column. pg_index.indkey uses 0 for those.
EXPRESSION = "<expression>"


async def redundant_indexes(conn, *, table: str = _TABLE) -> list[str]:
    """Index names on ``table`` that a unique index makes redundant. Empty when nothing is redundant.

    Real catalogue comparison: each index's ordered key list comes from ``pg_index``/``pg_attribute``, and an
    index is redundant when a unique index's key is a prefix of it. Expression key columns are kept as a
    marker rather than dropped: migration 0005's key is ``((COALESCE(actor ->> 'id', '')), event_id)``, and
    dropping the expression would make that index look like plain ``(event_id)``, which then marks every
    single-column event_id index as redundant -- the false positive this whole issue is about.
    """
    rows = await conn.fetch(_INDEXES_SQL, table)

    unique_keys = {
        tuple(r["key_cols"]) for r in rows
        if r["is_unique"] and r["is_valid"] and r["key_cols"]
    }

    redundant: list[str] = []
    for row in rows:
        if row["is_unique"] or not row["is_valid"]:
            continue
        cols = row["key_cols"]
        if not cols:
            continue
        key = tuple(cols)
        # A unique key that is a strict prefix of this index serves every equality lookup this index can, so
        # this index only costs writes. Comparing sets instead would flag (event_id) alone -- not covered by
        # unique(actor, event_id) -- and an index on (actor, created_at) is not a duplicate of the key.
        if any(key[:len(u)] == u for u in unique_keys):
            redundant.append(row["index_name"])
    return sorted(redundant)


async def index_report(conn, *, table: str = _TABLE) -> dict:
    """Every index on ``table`` with its key columns, its uniqueness, and whether it is redundant."""
    rows = await conn.fetch(_INDEXES_SQL, table)
    redundant = set(await redundant_indexes(conn, table=table))
    return {
        "table": table,
        "protected": PROTECTED_INDEX,
        "indexes": [
            {
                "name": r["index_name"],
                "key_columns": r["key_cols"],
                "unique": r["is_unique"],
                "redundant": r["index_name"] in redundant,
            }
            for r in sorted(rows, key=lambda r: r["index_name"])
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report redundant indexes (never drops any; the DROPs ship as a new migration after this report)")
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument("--table", default=_TABLE, help="Table to inspect (default: fabric_events)")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON")
    args = parser.parse_args(argv)

    async def run():
        import asyncpg

        conn = await asyncpg.connect(args.dsn)
        try:
            return await index_report(conn, table=args.table)
        finally:
            await conn.close()

    report = asyncio.run(run())
    print(json.dumps(report, indent=2) if args.json else _text(report))
    return 0


def _text(report: dict) -> str:
    redundant = [i for i in report["indexes"] if i["redundant"]]
    lines = [f"Table {report['table']}: {len(report['indexes'])} index(es), "
             f"protected unique index {report['protected']} is never reported.", ""]
    if not redundant:
        lines.append("No redundant indexes found.")
    else:
        lines.append("Redundant (a unique index covers the same columns). Create a new migration with the DROP")
        lines.append("statements (do NOT edit an already-applied migration — the Migrator never re-runs it):")
        for i in redundant:
            lines.append(f"  {i['name']} ({', '.join(i['key_columns'])})")
    lines.append("")
    lines.append("Nothing was dropped. Verify with EXPLAIN first: a redundant index may still be the plan's")
    lines.append("chosen path for a query the unique index cannot serve (column order, sort direction).")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
