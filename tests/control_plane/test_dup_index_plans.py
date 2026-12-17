"""Tests for duplicate actor-event index detection (issue #1069).

Real Postgres, no mocks. Verifies:
1. redundant_indexes identifies duplicate indexes
2. Unique index is preserved
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scripts.check_index_plans import redundant_indexes

MIGRATION_PATH = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations" / "0059_drop_duplicate_actor_event_indexes.sql"


@pytest.fixture(scope="function")
def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    import uuid
    
    container_name = f"test-dup-index-{uuid.uuid4().hex[:8]}"
    
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54323:5432",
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
    
    yield "postgresql://postgres:test@localhost:54323/test_db"
    
    subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.mark.asyncio
async def test_redundant_indexes_identifies_duplicates(postgres_container):
    """redundant_indexes returns duplicate indexes, preserves unique."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create fabric_events table with unique index
        await conn.execute("""
            CREATE TABLE fabric_events (
                id SERIAL PRIMARY KEY,
                actor_id TEXT NOT NULL,
                event_id TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX fabric_events_actor_event_unique 
            ON fabric_events(actor_id, event_id)
        """)
        
        # Create duplicate non-unique indexes
        await conn.execute("""
            CREATE INDEX fabric_events_actor_event_idx 
            ON fabric_events(actor_id, event_id)
        """)
        await conn.execute("""
            CREATE INDEX fabric_events_actor_event_id_idx 
            ON fabric_events(actor_id, event_id)
        """)
        
        # Identify redundant indexes
        redundant = await redundant_indexes(conn)
        
        # Should find the two non-unique duplicates
        assert "fabric_events_actor_event_idx" in redundant
        assert "fabric_events_actor_event_id_idx" in redundant
        
        # Should not include the unique index
        assert "fabric_events_actor_event_unique" not in redundant
        
        # Verify unique index still exists
        indexes = await conn.fetch("""
            SELECT indexname FROM pg_indexes 
            WHERE tablename = 'fabric_events' 
            AND indexname = 'fabric_events_actor_event_unique'
        """)
        assert len(indexes) == 1
    finally:
        await conn.close()


def test_migration_file_exists():
    """The migration file exists."""
    assert MIGRATION_PATH.exists(), f"Missing {MIGRATION_PATH}"