"""W1: Inspector partition retention job (issue #1053).

Drops day partitions older than a configurable ingest-time TTL.
Defaults to report-only (dry_run=True, enabled=False).
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionConfig:
    """Configuration for inspector partition retention.
    
    ttl_days: Age threshold for partitions to drop (default 30).
    enabled: Must be True for run() to drop partitions (default False).
    dry_run: If True, only report partitions that would be dropped (default True).
    """
    ttl_days: int = 30
    enabled: bool = False
    dry_run: bool = True


def _partition_name_to_date(part_name: str) -> date | None:
    """Extract the date from a partition name like 'inspector_events_y2026m12d05'.
    
    Returns None if the name doesn't match the pattern.
    """
    match = re.search(r"inspector_events_y(\d{4})m(\d{2})d(\d{2})", part_name)
    if not match:
        return None
    
    year, month, day = match.groups()
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


async def plan(conn, cfg: RetentionConfig) -> list[str]:
    """Return the list of partitions older than ttl_days.
    
    Does not drop anything. Used for reporting and dry-run mode.
    """
    cutoff = date.today() - timedelta(days=cfg.ttl_days)
    
    # Get all partitions for inspector_events
    partitions = await conn.fetch("""
        SELECT inhrelid::regclass::text AS part_name
        FROM pg_inherits
        WHERE inhparent = 'inspector_events'::regclass
        ORDER BY inhrelid::regclass::text
    """)
    
    old_partitions = []
    for row in partitions:
        part_name = row["part_name"]
        part_date = _partition_name_to_date(part_name)
        
        if part_date and part_date < cutoff:
            old_partitions.append(part_name)
    
    return old_partitions


async def run(conn, cfg: RetentionConfig) -> list[str]:
    """Drop partitions older than ttl_days.
    
    Returns the list of partitions that were dropped (or would be dropped in dry-run).
    Does nothing if enabled=False.
    """
    if not cfg.enabled:
        log.info("inspector retention is disabled (enabled=False)")
        return []
    
    old_partitions = await plan(conn, cfg)
    
    if not old_partitions:
        log.info("no partitions older than %d days", cfg.ttl_days)
        return []
    
    if cfg.dry_run:
        log.info("dry-run: would drop %d partitions: %s", len(old_partitions), old_partitions)
        return old_partitions
    
    # Actually drop the partitions
    dropped = []
    for part_name in old_partitions:
        try:
            await conn.execute(f"DROP TABLE {part_name}")
            log.info("dropped partition %s", part_name)
            dropped.append(part_name)
        except Exception as exc:
            log.error("failed to drop partition %s: %s", part_name, exc)
    
    return dropped


def main(argv: list[str]) -> int:
    """CLI entry point for inspector partition retention."""
    parser = argparse.ArgumentParser(description="Inspector partition retention job")
    parser.add_argument("--dsn", required=True, help="PostgreSQL DSN")
    parser.add_argument("--ttl-days", type=int, default=30, help="Age threshold in days (default: 30)")
    parser.add_argument("--enabled", action="store_true", help="Enable real partition drops")
    parser.add_argument("--dry-run", action="store_true", help="Only report, do not drop")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    
    args = parser.parse_args(argv)
    
    cfg = RetentionConfig(
        ttl_days=args.ttl_days,
        enabled=args.enabled,
        dry_run=not args.enabled or args.dry_run,
    )
    
    import asyncio
    import json
    
    async def run_job():
        import asyncpg
        conn = await asyncpg.connect(args.dsn)
        try:
            return await run(conn, cfg)
        finally:
            await conn.close()
    
    partitions = asyncio.run(run_job())
    
    if args.json:
        print(json.dumps({"partitions": partitions, "count": len(partitions)}, indent=2))
    else:
        if not partitions:
            print("No partitions to drop.")
        else:
            print(f"Partitions {'that would be' if cfg.dry_run else ''} dropped ({len(partitions)}):")
            for part in partitions:
                print(f"  {part}")
    
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))