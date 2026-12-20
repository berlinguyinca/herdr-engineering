"""Age-based wg_assertion prune (issue #1066).

Reports old assertions without discarding the evidence for later refolds.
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
    """Count wg_assertion rows older than ttl_days.

    Applying a destructive prune is unsafe until a durable baseline preserves visibility.
    """
    if not config.enabled:
        log.debug("wg_assertion prune disabled, skipping")
        return 0

    if not config.dry_run:
        raise ValueError("cannot prune assertions required for refold and visibility")

    count_sql = """
        SELECT COUNT(*) FROM wg_assertion
        WHERE occurred_at < NOW() - make_interval(days => $1)
    """

    total_to_delete = await conn.fetchval(count_sql, config.ttl_days)
    log.info("wg_assertion prune: %d rows older than %d days", total_to_delete, config.ttl_days)

    return total_to_delete
