"""Age-based wg_assertion prune (issue #1066).

Moves old assertions without discarding the evidence for later refolds.
Default disabled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PruneConfig:
    """Configuration for wg_assertion prune job."""

    enabled: bool = False
    dry_run: bool = True
    ttl_days: int = 90
    batch_size: int = 1000

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.dry_run) is not bool:
            raise ValueError("enabled and dry_run must be boolean")
        if type(self.ttl_days) is not int or type(self.batch_size) is not int:
            raise ValueError("ttl_days and batch_size must be integers")
        if self.ttl_days < 0:
            raise ValueError(f"ttl_days must not be negative, got {self.ttl_days}")
        if self.batch_size <= 0:
            raise ValueError(f"batch_size must be positive, got {self.batch_size}")


async def prune(conn, config: PruneConfig) -> int:
    """Count candidates or move expired evidence atomically in bounded batches."""
    if not config.enabled:
        log.debug("wg_assertion prune disabled, skipping")
        return 0

    if not config.dry_run:
        from .work_graph_store import ADVISORY_LOCK

        if not await conn.fetchval("SELECT to_regclass('wg_assertion_baseline') IS NOT NULL"):
            raise ValueError("cannot prune without the refold baseline")
        if conn.is_in_transaction():
            raise ValueError("prune requires a dedicated connection outside a transaction")
        cutoff = await conn.fetchval("SELECT now() - make_interval(days => $1)", config.ttl_days)
        moved = 0
        last = None
        while True:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ADVISORY_LOCK)
                count, last = await conn.fetchrow(
                    """
                    WITH batch AS (
                        SELECT aid FROM wg_assertion WHERE occurred_at < $1
                        AND ($3::text IS NULL OR aid > $3) ORDER BY aid LIMIT $2
                    ), expired AS (
                        DELETE FROM wg_assertion a USING batch b WHERE a.aid=b.aid
                        RETURNING a.aid,a.event_key,a.source,a.source_sequence,a.occurred_at,
                                  a.rank,a.subject_kind,a.subject_id,a.mode,a.body
                    ), saved AS (
                        INSERT INTO wg_assertion_baseline
                            (aid,event_key,source,source_sequence,occurred_at,rank,subject_kind,subject_id,mode,body)
                        SELECT * FROM expired RETURNING aid
                    ) SELECT count(*), max(aid) FROM saved
                """,
                    cutoff,
                    config.batch_size,
                    last,
                )
            moved += count
            if count < config.batch_size:
                return moved

    count_sql = """
        SELECT COUNT(*) FROM wg_assertion
        WHERE occurred_at < NOW() - make_interval(days => $1)
    """

    total_to_delete = await conn.fetchval(count_sql, config.ttl_days)
    log.info("wg_assertion prune: %d rows older than %d days", total_to_delete, config.ttl_days)

    return total_to_delete
