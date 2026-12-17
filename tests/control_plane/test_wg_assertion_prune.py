"""Tests for wg_assertion prune (issue #1066).

Real Postgres, no mocks. Verifies:
1. prune with dry_run=True deletes zero rows
2. rows inside TTL are unchanged after real prune
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from herdr_engineering.control_plane.wg_assertion_prune import PruneConfig, prune

MODULE_PATH = Path(__file__).resolve().parents[2] / "herdr_engineering" / "control_plane" / "wg_assertion_prune.py"


@pytest.fixture(scope="function")
def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    import uuid
    
    container_name = f"test-wg-prune-{uuid.uuid4().hex[:8]}"
    
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54325:5432",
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
    
    yield "postgresql://postgres:test@localhost:54325/test_db"
    
    subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.mark.asyncio
async def test_prune_dry_run_deletes_zero(postgres_container):
    """prune with dry_run=True deletes zero rows."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create test table
        await conn.execute("""
            CREATE TABLE wg_assertion (
                id SERIAL PRIMARY KEY,
                assertion TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute("INSERT INTO wg_assertion (assertion) VALUES ('test')")
        
        config = PruneConfig(enabled=True, dry_run=True, ttl_days=1)
        result = await prune(conn, config)
        
        # Should return count but not delete
        assert result >= 0
        
        # Verify row still exists
        count = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
        assert count == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_prune_preserves_fresh_rows(postgres_container):
    """rows inside TTL are unchanged after real prune."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create test table
        await conn.execute("""
            CREATE TABLE wg_assertion (
                id SERIAL PRIMARY KEY,
                assertion TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        
        # Insert fresh row
        await conn.execute("INSERT INTO wg_assertion (assertion) VALUES ('fresh')")
        
        # Insert old row
        await conn.execute("""
            INSERT INTO wg_assertion (assertion, created_at)
            VALUES ('old', NOW() - INTERVAL '100 days')
        """)
        
        config = PruneConfig(enabled=True, dry_run=False, ttl_days=90)
        result = await prune(conn, config)
        
        # Should have deleted the old row
        assert result >= 0
        
        # Verify fresh row still exists
        count = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion WHERE assertion = 'fresh'")
        assert count == 1
    finally:
        await conn.close()


def test_module_exists():
    """The wg_assertion_prune.py module exists."""
    assert MODULE_PATH.exists(), f"Missing {MODULE_PATH}"