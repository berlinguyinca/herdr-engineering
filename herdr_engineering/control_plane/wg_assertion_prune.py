"""Age-based wg_assertion prune (issue #1066).

Provides prune(conn, ttl_days, dry_run=True) to delete old assertions in batches.
Default disabled.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class PruneConfig:
    """Configuration for wg_assertion prune job."""
    enabled: bool = False
    dry_run: bool = True
    ttl_days: int = 90
    batch_size: int = 1000

    def __post_init__(self):
        if self.ttl_days < 0:
            raise ValueError(f"ttl_days must not be negative, got {self.ttl_days}")
        if self.batch_size <= 0:
            raise ValueError(f"batch_size must be positive, got {self.batch_size}")


async def prune(conn, config: PruneConfig) -> int:
    """Prune wg_assertion rows older than ttl_days.

    Returns the number of rows deleted (or would be deleted if dry_run=True).
    """
    if not config.enabled:
        log.debug("wg_assertion prune disabled, skipping")
        return 0

    # Count rows to be deleted
    count_sql = """
        SELECT COUNT(*) FROM wg_assertion
        WHERE occurred_at < NOW() - make_interval(days => $1)
    """

    total_to_delete = await conn.fetchval(count_sql, config.ttl_days)
    log.info("wg_assertion prune: %d rows older than %d days", total_to_delete, config.ttl_days)

    if config.dry_run:
        log.info("dry_run=True, no rows deleted")
        return total_to_delete

    # Delete in batches
    deleted = 0
    while True:
        delete_sql = """
            DELETE FROM wg_assertion
            WHERE ctid IN (
                SELECT ctid FROM wg_assertion
                WHERE occurred_at < NOW() - make_interval(days => $2)
                LIMIT $1
            )
        """

        result = await conn.execute(delete_sql, config.batch_size, config.ttl_days)
        batch_deleted = int(result.split()[-1])

        if batch_deleted == 0:
            break

        deleted += batch_deleted
        log.info("wg_assertion prune: deleted batch of %d rows (%d total)", batch_deleted, deleted)

    return deleted
