"""One opt-in resource_usage batch, matching the observe-only retention report (#1065).

No scheduler enables this job. A dry run never acquires row locks. Use
retention_report.report for counts before scheduling any destructive batch.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from asyncpg import Connection

from .retention_report import RetentionTtls


@dataclass(frozen=True)
class TelemetryRetention:
    enabled: bool = False
    dry_run: bool = True
    ttls: RetentionTtls = field(default_factory=RetentionTtls)
    batch_size: int = 1000

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.dry_run) is not bool:
            raise ValueError("enabled and dry_run require booleans")
        if type(self.batch_size) is not int or self.batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        if not isinstance(self.ttls, RetentionTtls):
            raise ValueError("expected RetentionTtls")
        days = self.ttls.telemetry_days
        if days is not None and (type(days) is not int or days < 1):
            raise ValueError("telemetry_days must be a positive integer or unset")


async def run_batch(conn: Connection, cfg: TelemetryRetention) -> int:
    """Return the number actually deleted. Stop after one batch even if more rows qualify."""
    days = cfg.ttls.telemetry_days
    if not cfg.enabled or cfg.dry_run or days is None:
        return 0
    # The report uses elapsed days in UTC. Cast the cutoff explicitly so session
    # time zones and DST cannot turn a day into 23 or 25 hours.
    return await conn.fetchval(
        """
        WITH candidates AS (
            SELECT id FROM resource_usage
            WHERE occurred_at < statement_timestamp() - $1::bigint * interval '24 hours'
            ORDER BY occurred_at, id
            LIMIT $2 FOR UPDATE SKIP LOCKED
        ), removed AS (
            DELETE FROM resource_usage AS r
            USING candidates AS c
            WHERE r.id = c.id
            RETURNING r.id
        )
        SELECT count(*) FROM removed
    """,
        days,
        cfg.batch_size,
    )
