"""Tests for inspector partition retention (issue #1053).

Real Postgres, no mocks. Verifies:
1. plan() lists partitions older than ttl_days
2. dry_run does not drop partitions
3. run() with enabled=False does nothing
4. rollups are unchanged after a drop
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path

import pytest

from herdr_engineering.control_plane.inspector_retention import (
    RetentionConfig,
    _partition_name_to_date,
    plan,
    run,
)

MODULE_PATH = Path(__file__).resolve().parents[2] / "herdr_engineering" / "control_plane" / "inspector_retention.py"


@pytest.fixture(scope="function")
def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    import uuid
    
    container_name = f"test-inspector-retention-{uuid.uuid4().hex[:8]}"
    
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54326:5432",
        "postgres:16-alpine"
    ], check=True)
    
    for _ in range(30):
        result = subprocess.run(
            ["docker", "exec", container_name, "pg_isready", "-U", "postgres"],
            capture_output=True
        )
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        pytest.fail("Postgres container did not become ready")
    
    yield "postgresql://postgres:test@localhost:54326/test_db"
    
    subprocess.run(["docker", "stop", container_name], capture_output=True)


def test_partition_name_parsing():
    """Partition names can be parsed to extract the date."""
    assert _partition_name_to_date("inspector_events_y2026m12d05") == date(2026, 12, 5)
    assert _partition_name_to_date("inspector_events_y2025m01d15") == date(2025, 1, 15)
    assert _partition_name_to_date("invalid_name") is None


@pytest.mark.asyncio
async def test_plan_lists_old_partitions(postgres_container):
    """plan() returns partitions older than ttl_days."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create partitioned table
        await conn.execute("""
            CREATE TABLE inspector_events (
                event_id UUID PRIMARY KEY,
                ingest_time TIMESTAMPTZ NOT NULL
            ) PARTITION BY RANGE (ingest_time)
        """)
        
        # Create partitions at different ages
        today = date.today()
        for days_ago in [5, 10, 29, 31, 40, 50]:
            part_date = today - timedelta(days=days_ago)
            part_name = f"inspector_events_y{part_date.year}m{part_date.month:02d}d{part_date.day:02d}"
            part_start = part_date.isoformat()
            part_end = (part_date + timedelta(days=1)).isoformat()
            
            await conn.execute(f"""
                CREATE TABLE {part_name} PARTITION OF inspector_events
                FOR VALUES FROM ('{part_start}') TO ('{part_end}')
            """)
        
        cfg = RetentionConfig(ttl_days=30)
        old_parts = await plan(conn, cfg)
        
        # Should list partitions older than 30 days
        assert len(old_parts) == 2  # 40 and 50 days ago
        
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_dry_run_does_not_drop(postgres_container):
    """dry_run=True only reports, does not drop."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create partitioned table with one old partition
        await conn.execute("""
            CREATE TABLE inspector_events (
                event_id UUID PRIMARY KEY,
                ingest_time TIMESTAMPTZ NOT NULL
            ) PARTITION BY RANGE (ingest_time)
        """)
        
        old_date = date.today() - timedelta(days=40)
        part_name = f"inspector_events_y{old_date.year}m{old_date.month:02d}d{old_date.day:02d}"
        
        await conn.execute(f"""
            CREATE TABLE {part_name} PARTITION OF inspector_events
            FOR VALUES FROM ('{old_date.isoformat()}') TO ('{(old_date + timedelta(days=1)).isoformat()}')
        """)
        
        cfg = RetentionConfig(ttl_days=30, enabled=True, dry_run=True)
        result = await run(conn, cfg)
        
        # Should return the partition name
        assert len(result) == 1
        
        # Partition should still exist
        exists = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE tablename = $1)",
            part_name
        )
        assert exists is True
        
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_disabled_does_nothing(postgres_container):
    """enabled=False does nothing even if partitions are old."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create old partition
        await conn.execute("""
            CREATE TABLE inspector_events (
                event_id UUID PRIMARY KEY,
                ingest_time TIMESTAMPTZ NOT NULL
            ) PARTITION BY RANGE (ingest_time)
        """)
        
        old_date = date.today() - timedelta(days=40)
        await conn.execute(f"""
            CREATE TABLE inspector_events_y{old_date.year}m{old_date.month:02d}d{old_date.day:02d}
                PARTITION OF inspector_events
                FOR VALUES FROM ('{old_date.isoformat()}') TO ('{(old_date + timedelta(days=1)).isoformat()}')
        """)
        
        cfg = RetentionConfig(ttl_days=30, enabled=False)
        result = await run(conn, cfg)
        
        # Should return empty list
        assert len(result) == 0
        
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_rollups_unchanged_after_drop(postgres_container):
    """inspector_rollup rows are not affected by partition drops."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create partitioned table
        await conn.execute("""
            CREATE TABLE inspector_events (
                event_id UUID PRIMARY KEY,
                ingest_time TIMESTAMPTZ NOT NULL
            ) PARTITION BY RANGE (ingest_time)
        """)
        
        # Create rollup table
        await conn.execute("""
            CREATE TABLE inspector_rollup (
                day DATE,
                count BIGINT,
                PRIMARY KEY (day)
            )
        """)
        await conn.execute("INSERT INTO inspector_rollup VALUES (CURRENT_DATE, 100)")
        
        # Create old partition
        old_date = date.today() - timedelta(days=40)
        await conn.execute(f"""
            CREATE TABLE inspector_events_y{old_date.year}m{old_date.month:02d}d{old_date.day:02d}
                PARTITION OF inspector_events
                FOR VALUES FROM ('{old_date.isoformat()}') TO ('{(old_date + timedelta(days=1)).isoformat()}')
        """)
        
        # Drop it
        cfg = RetentionConfig(ttl_days=30, enabled=True, dry_run=False)
        await run(conn, cfg)
        
        # Rollup should be unchanged
        count = await conn.fetchval("SELECT count FROM inspector_rollup WHERE day = CURRENT_DATE")
        assert count == 100
        
    finally:
        await conn.close()


def test_module_exists():
    """The inspector_retention.py module exists."""
    assert MODULE_PATH.exists(), f"Missing {MODULE_PATH}"
