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


async def prune(conn, config: PruneConfig) -> int:
    """Prune wg_assertion rows older than ttl_days.
    
    Returns the number of rows deleted (or would be deleted if dry_run=True).
    """
    if not config.enabled:
        log.debug("wg_assertion prune disabled, skipping")
        return 0
    
    cutoff = f"NOW() - INTERVAL '{config.ttl_days} days'"
    
    # Count rows to be deleted
    count_sql = f"""
        SELECT COUNT(*) FROM wg_assertion
        WHERE created_at < {cutoff}
    """
    
    total_to_delete = await conn.fetchval(count_sql)
    log.info("wg_assertion prune: %d rows older than %d days", total_to_delete, config.ttl_days)
    
    if config.dry_run:
        log.info("dry_run=True, no rows deleted")
        return total_to_delete
    
    # Delete in batches
    deleted = 0
    while True:
        delete_sql = f"""
            DELETE FROM wg_assertion
            WHERE ctid IN (
                SELECT ctid FROM wg_assertion
                WHERE created_at < {cutoff}
                LIMIT $1
            )
        """
        
        result = await conn.execute(delete_sql, config.batch_size)
        batch_deleted = int(result.split()[-1])
        
        if batch_deleted == 0:
            break
        
        deleted += batch_deleted
        log.info("wg_assertion prune: deleted batch of %d rows (%d total)", batch_deleted, deleted)
    
    return deleted