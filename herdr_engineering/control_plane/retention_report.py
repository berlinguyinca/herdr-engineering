"""Observe-only retention report (issue #1063).

Reports row counts that would be deleted by TTL policies without deleting anything.
Used by operators to decide TTL values before enabling deletion.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class RetentionTtls:
    """TTL configuration for retention report (all in days, None = skip)."""

    telemetry_days: int | None = None
    archive_days: int | None = None
    wg_assertion_days: int | None = None


async def report(conn, ttls: RetentionTtls) -> dict[str, int]:
    """Count rows that would be deleted by each TTL policy.

    Returns a dict of table_name -> row_count. Does not delete anything.
    """
    counts = {}
    now = datetime.now(UTC)

    if ttls.telemetry_days is not None:
        cutoff = now - timedelta(days=ttls.telemetry_days)
        count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM resource_usage
            WHERE occurred_at < $1
        """,
            cutoff,
        )
        counts["resource_usage"] = count

    if ttls.archive_days is not None:
        cutoff = now - timedelta(days=ttls.archive_days)
        count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM fabric_events_archive
            WHERE archived_at < $1 AND entity_type IS DISTINCT FROM 'inspector'
        """,
            cutoff,
        )
        counts["fabric_events_archive"] = count

    if ttls.wg_assertion_days is not None:
        cutoff = now - timedelta(days=ttls.wg_assertion_days)
        count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM wg_assertion
            WHERE occurred_at < $1
        """,
            cutoff,
        )
        counts["wg_assertion"] = count

    return counts


def main(argv: list[str]) -> int:
    """CLI entry point for retention report."""
    parser = argparse.ArgumentParser(
        description="Report rows that would be deleted by TTL policies (observe-only)"
    )
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument(
        "--telemetry-days", type=int, help="TTL for telemetry (resource_usage) in days"
    )
    parser.add_argument(
        "--archive-days", type=int, help="TTL for archive (fabric_events_archive) in days"
    )
    parser.add_argument("--wg-assertion-days", type=int, help="TTL for wg_assertion in days")
    parser.add_argument("--json", action="store_true", help="Output as JSON")

    args = parser.parse_args(argv)

    ttls = RetentionTtls(
        telemetry_days=args.telemetry_days,
        archive_days=args.archive_days,
        wg_assertion_days=args.wg_assertion_days,
    )

    import asyncio

    async def run_report():
        import asyncpg

        conn = await asyncpg.connect(args.dsn)
        try:
            return await report(conn, ttls)
        finally:
            await conn.close()

    counts = asyncio.run(run_report())

    if args.json:
        print(json.dumps(counts, indent=2))
    else:
        if not counts:
            print("No TTLs configured or no rows would be deleted.")
        else:
            print("Rows that would be deleted:")
            for table, count in sorted(counts.items()):
                print(f"  {table}: {count}")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
