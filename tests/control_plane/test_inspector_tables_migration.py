"""Integration test for migration 0057: inspector telemetry tables.

Tests that the migration creates the partitioned inspector_events table, inspector_rollup, and rollup_seen,
and that it is idempotent (applying twice succeeds).
"""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator

MIGRATION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"


@pytest.fixture
def postgres_container():
    """Start a temporary PostgreSQL container for testing."""
    # Use a unique name to avoid conflicts
    container_name = "test-inspector-migration-" + str(asyncio.get_event_loop().time()).replace(".", "-")
    
    # Start PostgreSQL 15 container
    result = subprocess.run(
        [
            "docker", "run", "--rm", "-d",
            "--name", container_name,
            "-e", "POSTGRES_PASSWORD=test",
            "-e", "POSTGRES_DB=test_db",
            "-p", "54320:5432",  # Use a non-standard port to avoid conflicts
            "postgres:15"
        ],
        capture_output=True,
        text=True
    )
    
    if result.returncode != 0:
        pytest.skip(f"Could not start PostgreSQL container: {result.stderr}")
    
    # Wait for PostgreSQL to be ready
    import time
    for _ in range(30):
        result = subprocess.run(
            ["docker", "exec", container_name, "pg_isready", "-U", "postgres"],
            capture_output=True
        )
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        subprocess.run(["docker", "stop", container_name], capture_output=True)
        pytest.fail("PostgreSQL container did not become ready in time")
    
    yield f"postgresql://postgres:test@localhost:54320/test_db"
    
    # Cleanup
    subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.mark.asyncio
async def test_inspector_tables_migration_creates_tables(postgres_container):
    """Test that migration 0057 creates the required tables."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        migrator = Migrator(conn)
        applied = await migrator.apply(str(MIGRATION_DIR))
        
        # Check that 0057 was applied
        assert any("0057_inspector_telemetry_tables.sql" in f for f in applied)
        
        # Verify tables exist
        tables = await conn.fetch("""
            SELECT table_name FROM information_schema.tables 
            WHERE table_schema = 'public' 
            AND table_name IN ('inspector_events', 'inspector_rollup', 'rollup_seen')
            ORDER BY table_name
        """)
        table_names = [row["table_name"] for row in tables]
        assert "inspector_events" in table_names
        assert "inspector_rollup" in table_names
        assert "rollup_seen" in table_names
        
        # Verify inspector_events is partitioned
        relkind = await conn.fetchval("""
            SELECT relkind FROM pg_class 
            WHERE relname = 'inspector_events'
        """)
        assert relkind.decode() == "p"  # 'p' = partitioned table
        
        # Verify partitions were created (at least today's partition)
        partition_count = await conn.fetchval("""
            SELECT count(*) FROM pg_inherits i
            JOIN pg_class c ON c.oid = i.inhrelid
            WHERE i.inhparent = to_regclass('inspector_events')
        """)
        assert partition_count >= 1
        
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_inspector_tables_migration_is_idempotent(postgres_container):
    """Test that applying the migration twice succeeds (idempotent)."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        migrator = Migrator(conn)
        
        # First application
        applied1 = await migrator.apply(str(MIGRATION_DIR))
        assert any("0057_inspector_telemetry_tables.sql" in f for f in applied1)
        
        # Second application should succeed but not re-apply 0057
        applied2 = await migrator.apply(str(MIGRATION_DIR))
        
        # The migration should not be in the second list (already applied)
        assert not any("0057_inspector_telemetry_tables.sql" in f for f in applied2)
        
        # Tables should still exist
        table_exists = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' 
                AND table_name = 'inspector_events'
            )
        """)
        assert table_exists
        
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_inspector_tables_migration_does_not_alter_fabric_events(postgres_container):
    """Test that the migration is additive only and does not change fabric_events."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        migrator = Migrator(conn)
        
        # Create a minimal fabric_events table first (simulating pre-migration state)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fabric_events (
                event_id UUID PRIMARY KEY,
                entity_type TEXT,
                ingest_time TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        
        # Get schema before migration
        before = await conn.fetch("""
            SELECT column_name, data_type 
            FROM information_schema.columns 
            WHERE table_name = 'fabric_events'
            ORDER BY ordinal_position
        """)
        
        # Apply migration
        await migrator.apply(str(MIGRATION_DIR))
        
        # Get schema after migration
        after = await conn.fetch("""
            SELECT column_name, data_type 
            FROM information_schema.columns 
            WHERE table_name = 'fabric_events'
            ORDER BY ordinal_position
        """)
        
        # Schema should be unchanged
        assert len(before) == len(after)
        for b, a in zip(before, after):
            assert b["column_name"] == a["column_name"]
            assert b["data_type"] == a["data_type"]
        
    finally:
        await conn.close()