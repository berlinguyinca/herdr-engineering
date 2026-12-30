"""Redundant-index detection on ``fabric_events`` (issue #1069).

Migration 0005 creates a UNIQUE index on ``fabric_events((COALESCE(actor ->> 'id', '')), event_id)``. Any
non-unique index that duplicates that key costs a write amplification on the hottest table in the control plane
for no read benefit -- a B-tree on the same leading columns answers the same queries.

The report reads actual query plans without executing the queries. Compare before and after the
manual migration on a private restore. No index changes are made by the reporter.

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
    return sorted(
        r["index_name"]
        for r in rows
        if not r["is_unique"] and r["is_valid"] and r["eligible"] and r["signature"] in unique
    )


def _plan_indexes(plan: dict) -> list[str]:
    names = [plan["Index Name"]] if "Index Name" in plan else []
    for child in plan.get("Plans", ()):
        names.extend(_plan_indexes(child))
    return names


async def _plans(conn) -> dict:
    probes = {
        "lookup": "SELECT * FROM public.fabric_events WHERE coalesce(actor->>'id','')='probe' AND event_id='probe'",
        "actor_page": "SELECT event_id FROM public.fabric_events WHERE coalesce(actor->>'id','')='probe' ORDER BY event_id LIMIT 50",
    }
    keys = {
        row["name"]
        for row in await conn.fetch("""SELECT c.relname AS name FROM pg_index i
        JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_index u ON u.indrelid=i.indrelid
        JOIN pg_class uc ON uc.oid=u.indexrelid
        WHERE u.indexrelid=to_regclass('public.uq_fabric_events_actor_event_id')
          AND u.indrelid='public.fabric_events'::regclass AND u.indisunique AND u.indisvalid
          AND u.indnkeyatts=2 AND u.indpred IS NULL
          AND i.indisvalid AND i.indpred IS NULL AND i.indnkeyatts=2
          AND i.indkey[0]=u.indkey[0] AND i.indkey[1]=u.indkey[1] AND c.relam=uc.relam
          AND i.indcollation=u.indcollation AND i.indclass=u.indclass AND i.indoption=u.indoption
          AND pg_get_expr(i.indexprs,i.indrelid)=pg_get_expr(u.indexprs,u.indrelid)""")
    }
    result = {}
    for name, query in probes.items():
        raw = await conn.fetchval("EXPLAIN (FORMAT JSON) " + query)
        indexes = _plan_indexes(json.loads(raw)[0]["Plan"])
        result[name] = {
            "indexes": indexes,
            "uses_protected": PROTECTED_INDEX in indexes,
            "uses_actor_key": bool(keys.intersection(indexes)),
        }
    return result


async def index_report(conn, *, table: str = _TABLE) -> dict:
    """Every index on ``table`` with its key columns, its uniqueness, and whether it is redundant."""
    rows = await conn.fetch(_INDEXES_SQL, table)
    redundant = set(_redundant(rows))
    return {
        "table": table,
        "plans": await _plans(conn)
        if table == _TABLE and any(r["index_name"] == PROTECTED_INDEX for r in rows)
        else {},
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
        description="Report redundant indexes and compare actor lookup plans on isolated restores"
    )
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument("--table", default=_TABLE, help="Table to inspect (default: fabric_events)")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON")
    parser.add_argument(
        "--after-dsn", help="Second private restore with the manual migration applied"
    )
    args = parser.parse_args(argv)
    if args.after_dsn and args.table != _TABLE:
        parser.error("--after-dsn requires --table fabric_events")

    async def run(dsn):
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            async with conn.transaction(readonly=True):
                return await index_report(conn, table=args.table)
        finally:
            await conn.close()

    report = asyncio.run(run(args.dsn))
    if args.after_dsn:
        report["after"] = asyncio.run(run(args.after_dsn))
    print(json.dumps(report, indent=2) if args.json else _text(report))
    if args.after_dsn:
        plans = report["after"]["plans"]
        if not plans or not all(p["uses_actor_key"] for p in plans.values()):
            return 1
    return 0


def _text(report: dict) -> str:
    redundant = [i for i in report["indexes"] if i["redundant"]]
    lines = [
        f"Table {report['table']}: {len(report['indexes'])} index(es), "
        f"protected unique index {report['protected']} is never reported.",
        "",
    ]
    if not redundant:
        lines.append("No redundant indexes found.")
    else:
        lines.append("Exact duplicates of valid unique indexes")
        lines.extend(i["name"] for i in redundant)
    for label, data in (("before", report), ("after", report.get("after", {}))):
        for query, plan in data.get("plans", {}).items():
            lines.append(
                f"{label} {query} indexes={plan['indexes']} uses_protected={plan['uses_protected']} uses_actor_key={plan['uses_actor_key']}"
            )
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
