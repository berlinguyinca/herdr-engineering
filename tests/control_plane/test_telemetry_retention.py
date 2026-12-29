"""Real PostgreSQL coverage of the private, opt-in telemetry batch."""

import asyncio
from dataclasses import replace
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.retention_report import RetentionTtls, report
from herdr_engineering.control_plane.telemetry_retention import TelemetryRetention, run_batch
from tests.control_plane._private_pg import private_postgres

MIGRATIONS = Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations"


@pytest.mark.parametrize(
    "options",
    [
        {"enabled": "false"},
        {"dry_run": 0},
        {"batch_size": True},
        {"batch_size": 0},
        {"batch_size": -1},
        {"batch_size": 1.1},
        {"ttls": RetentionTtls(telemetry_days=True)},
        {"ttls": RetentionTtls(telemetry_days=0)},
        {"ttls": RetentionTtls(telemetry_days=-1)},
    ],
)
def test_rejects_ambiguous_or_nonpositive_limits(options):
    with pytest.raises(ValueError):
        TelemetryRetention(**options)


def test_batches_are_bounded_and_preserve_domain_history():
    async def exercise(dsn):
        conn = await asyncpg.connect(dsn)
        lock = await asyncpg.connect(dsn)
        try:
            await conn.execute("""
            INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,source_timestamp)
            VALUES ('e1',1,'MissionCreated','mission',now()-interval '90 days');
            INSERT INTO inspector_rollup(day,session_id,agent_id,model_id,tool_name,event_kind,input_tokens)
            VALUES (current_date-90,'s','a','model','tool','usage',13);
            INSERT INTO resource_usage(occurred_at,kind) SELECT now() - n*interval '1 day','sample'
            FROM unnest(ARRAY[80,70,60,50,10,1]) n;
            """)
            defaults = TelemetryRetention()
            assert defaults.enabled is False and defaults.dry_run is True
            ttl = RetentionTtls(telemetry_days=30)
            apply = TelemetryRetention(enabled=True, dry_run=False, ttls=ttl, batch_size=2)
            assert await run_batch(conn, replace(apply, enabled=False)) == 0
            assert await run_batch(conn, replace(apply, ttls=RetentionTtls(archive_days=1))) == 0
            assert await run_batch(conn, replace(apply, dry_run=True)) == 0
            assert await report(conn, ttl) == {"resource_usage": 4}
            async with lock.transaction():
                await lock.execute("SELECT id FROM resource_usage WHERE id=1 FOR UPDATE")
                assert await asyncio.wait_for(run_batch(conn, apply), 5) == 2
                assert await conn.fetchval(
                    "SELECT array_agg(id ORDER BY id) FROM resource_usage"
                ) == [1, 4, 5, 6]
            assert await run_batch(conn, apply) == 2
            assert await run_batch(conn, apply) == 0
            assert await conn.fetchval("SELECT array_agg(id ORDER BY id) FROM resource_usage") == [
                5,
                6,
            ]
            assert await conn.fetchval("SELECT event_id FROM fabric_events") == "e1"
            assert await conn.fetchval("SELECT input_tokens FROM inspector_rollup") == 13
        finally:
            await lock.close()
            await conn.close()

    with private_postgres(
        MIGRATIONS / "0001_control_plane.sql", MIGRATIONS / "0057_inspector_telemetry_tables.sql"
    ) as dsn:
        if not dsn:
            pytest.skip("private PostgreSQL required")
        asyncio.run(exercise(dsn))
