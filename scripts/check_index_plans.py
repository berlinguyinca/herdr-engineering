"""Redundant-index detection on ``fabric_events`` (issue #1069).

Migration 0005 creates a UNIQUE index on ``fabric_events((COALESCE(actor ->> 'id', '')), event_id)``. Any
non-unique index that duplicates that key costs a write amplification on the hottest table in the control plane
for no read benefit -- a B-tree on the same leading columns answers the same queries.

This script only REPORTS. It never drops anything: after reading this report, create a new migration
(e.g. ``0060_drop_duplicate_actor_event_indexes.sql``) with the DROP statements. Migration 0059 is a
hold-back template: the Migrator skips comment-only files without recording a version, so the DROPs
only run once an operator puts them in a new migration after the latest version.
An index-dropping tool that ran itself against a live database would be the wrong shape for a change
whose whole risk is "did any plan depend on this index".

Detection is by column signature, not by name matching: an index is redundant when a unique index exists whose
access method, keys, expressions and options match exactly. Name-based matching ("any index with actor and event in the
definition") would flag an index on (actor_id, created_at) -- which is not redundant at all.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

#: The unique index migration 0005 creates. Used only to describe what is preserved in the report.
PROTECTED_INDEX = "uq_fabric_events_actor_event_id"

_TABLE = "fabric_events"


_INDEXES_SQL = """
        SELECT c.relname AS index_name,
               i.indisunique AS is_unique,
               i.indisvalid AS is_valid,
               i.indpred IS NULL AND i.indnkeyatts = i.indnatts AS eligible,
               ROW(c.relam, i.indkey, i.indcollation, i.indclass, i.indoption,
                   pg_get_expr(i.indexprs, i.indrelid))::text AS signature,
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
        GROUP BY c.relname, i.indisunique, i.indisvalid, eligible, signature
        """

#: A key column that is an expression rather than a plain column. pg_index.indkey uses 0 for those.
EXPRESSION = "<expression>"


async def redundant_indexes(conn, *, table: str = _TABLE) -> list[str]:
    """Index names on ``table`` that a unique index makes redundant. Empty when nothing is redundant.

    Only compare full, valid indexes without INCLUDE payloads. Display labels are lossy.
    """
    rows = await conn.fetch(_INDEXES_SQL, table)
    return _redundant(rows)


def _redundant(rows) -> list[str]:
    unique = {r["signature"] for r in rows if r["is_unique"] and r["is_valid"] and r["eligible"]}
    return sorted(r["index_name"] for r in rows if not r["is_unique"] and r["is_valid"]
                  and r["eligible"] and r["signature"] in unique)


async def index_report(conn, *, table: str = _TABLE) -> dict:
    """Every index on ``table`` with its key columns, its uniqueness, and whether it is redundant."""
    rows = await conn.fetch(_INDEXES_SQL, table)
    redundant = set(_redundant(rows))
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
