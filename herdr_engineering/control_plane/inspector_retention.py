"""Inspector partition retention (issue #1053, control-plane memory design W1).

Drops day partitions of ``inspector_events`` older than an ingest-time TTL. Off and report-only by default:
``RetentionConfig()`` is ``enabled=False, dry_run=True``, so importing this module and calling ``run`` changes
nothing.

Two independent gates, both of which must open before a partition is dropped:

* ``enabled`` -- the job may act at all.
* ``dry_run`` -- the job reports only.

``plan()`` always answers "which partitions are past the TTL", whether or not the job is enabled, so an
operator can see what retention *would* do without enabling anything. ``run()`` returns that same list in
dry-run mode; only an enabled, non-dry-run call drops.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date

log = logging.getLogger(__name__)

#: Partition names are made by migration 0057 and ``fabric_partitioning.ensure_partitions`` from the day
#: they cover. A partition whose name does not carry a date is never dropped: it is not ours to interpret.
_NAME = re.compile(r"^inspector_events_y(\d{4})m(\d{2})d(\d{2})$")


@dataclass(frozen=True)
class RetentionConfig:
    """Retention settings. Defaults are safe: nothing is enabled and nothing is dropped."""

    ttl_days: int = 30
    enabled: bool = False
    dry_run: bool = True

    def __post_init__(self) -> None:
        if self.ttl_days < 0:
            raise ValueError(f"ttl_days must not be negative, got {self.ttl_days}")


def _partition_date(part_name: str) -> date | None:
    """The day a partition name covers, or None when the name is not one of ours."""
    match = _NAME.match(part_name.split(".")[-1])  # tolerate a schema-qualified name
    if not match:
        return None
    year, month, day = (int(g) for g in match.groups())
    try:
        return date(year, month, day)
    except ValueError:  # e.g. y2026m13d45: a name that looks ours but is not
        return None


async def plan(conn, cfg: RetentionConfig) -> list[str]:
    """Partitions whose day is entirely older than ``cfg.ttl_days``, oldest first.

    Reads the partition bounds from the catalog rather than parsing names alone, so a partition is only ever a
    candidate when *every* row it could hold is past the cutoff. Require a recognized name and a finite expired upper bound.

    Drops nothing, and is safe to call whatever ``enabled``/``dry_run`` say.
    """

    rows = await conn.fetch(
        """
        SELECT c.relname AS part_name,
               COALESCE(pg_get_expr(c.relpartbound, c.oid), '') AS bounds
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_class parent ON parent.oid = i.inhparent
        WHERE parent.oid = to_regclass('public.inspector_events')
          AND c.relnamespace = parent.relnamespace
          AND c.relispartition
          AND substring(pg_get_expr(c.relpartbound, c.oid)
                        FROM $$ TO [(]'([^']+)'[)]$$)::timestamptz <= CURRENT_DATE - $1::int
        """, cfg.ttl_days)

    candidates: list[tuple[date, str]] = []
    for row in rows:
        part_name = row["part_name"]
        # A DEFAULT partition holds anything, including fresh rows, so it is never a candidate. Its bounds
        # render as "DEFAULT"; a RANGE partition renders as "FOR VALUES FROM ('2026-11-07') TO ('2026-11-08')".
        # An unparseable bound is also skipped: a partition whose bounds this cannot read is not ours to drop.
        if not row["bounds"].upper().startswith("FOR VALUES"):
            continue
        day = _partition_date(part_name)
        if day is not None:
            candidates.append((day, part_name))

    candidates.sort()
    return [name for _, name in candidates]


async def run(conn, cfg: RetentionConfig) -> list[str]:
    """Drop the expired partitions, or report them. Returns the partitions it acted on.

    When ``dry_run`` is True, the job reports what it *would* drop without dropping anything. This works whether
    ``enabled`` is True or False, so an operator can see the state before flipping ``enabled`` on. Only an enabled,
    non-dry-run call actually drops.
    """
    expired = await plan(conn, cfg)
    if not expired:
        log.info("no inspector partitions older than %d days", cfg.ttl_days)
        return []

    if cfg.dry_run:
        log.info("dry run: would drop %d partition(s): %s", len(expired), ", ".join(expired))
        return expired

    if not cfg.enabled:
        log.info("inspector partition retention is disabled (enabled=False); not dropping")
        return expired

    dropped: list[str] = []
    failed: list[str] = []
    for part_name in expired:
        # Re-derive the identifier from the catalog name we just read, and quote it. It came from pg_class, so
        # it is a real relation, but quoting keeps a hostile name from becoming two statements.
        quoted = 'public."{}"'.format(part_name.replace('"', '""'))
        try:
            async with conn.transaction():
                # Serialize partition maintenance and recheck catalog membership before removal.
                await conn.execute("LOCK TABLE ONLY public.inspector_events IN ACCESS EXCLUSIVE MODE")
                await conn.execute(f"LOCK TABLE {quoted} IN ACCESS EXCLUSIVE MODE")
                if part_name not in await plan(conn, cfg):
                    continue
                await conn.execute(f"DROP TABLE {quoted}")
        except Exception as exc:  # one bad partition must not abandon the rest
            failed.append(part_name)
            log.error("could not drop partition %s: %s", part_name, exc)
            continue
        log.info("dropped partition %s", part_name)
        dropped.append(part_name)
    if failed:
        raise RuntimeError("could not drop inspector partitions: " + ", ".join(failed))
    return dropped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspector partition retention (report-only by default)")
    parser.add_argument("--dsn", required=True, help="PostgreSQL DSN")
    parser.add_argument("--ttl-days", type=int, default=30)
    parser.add_argument("--enabled", action="store_true",
                        help="let the job act; requires --dry-run to be absent")
    parser.add_argument("--dry-run", action="store_true", help="report only (the default)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.ttl_days < 0:
        parser.error("--ttl-days must not be negative")

    # When enabled is absent, force dry_run on so plan() still reads the catalog and reports.
    cfg = RetentionConfig(ttl_days=args.ttl_days, enabled=args.enabled,
                          dry_run=args.dry_run or not args.enabled)

    async def run_job() -> list[str]:
        import asyncpg

        conn = await asyncpg.connect(args.dsn)
        try:
            return await run(conn, cfg)
        finally:
            await conn.close()

    partitions = asyncio.run(run_job())

    if args.json:
        print(json.dumps({"partitions": partitions, "count": len(partitions),
                          "enabled": cfg.enabled, "dry_run": cfg.dry_run}, indent=2))
    else:
        verb = "would be" if cfg.dry_run else "were"
        if not partitions:
            print("No expired inspector partitions.")
        else:
            print(f"Partition(s) {verb} dropped ({len(partitions)}), ttl_days={cfg.ttl_days}:")
            for part in partitions:
                print(f"  {part}")
        if not cfg.enabled:
            print("\nThe job is disabled; pass --enabled to let it act.")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
