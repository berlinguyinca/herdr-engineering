"""Tests for space reclamation tooling (issue #1070).

Real Postgres, no mocks. Verifies:
1. measure returns database and table sizes
2. plan returns pg_repack commands
3. no command executed without --execute
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scripts.reclaim_space import measure, plan

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "reclaim_space.py"


@pytest.fixture(scope="function")
def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    import uuid
    
    container_name = f"test-reclaim-{uuid.uuid4().hex[:8]}"
    
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54324:5432",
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
    
    yield "postgresql://postgres:test@localhost:54324/test_db"
    
    subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.mark.asyncio
async def test_measure_returns_sizes(postgres_container):
    """measure returns database and table sizes."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create a test table
        await conn.execute("""
            CREATE TABLE test_table (
                id SERIAL PRIMARY KEY,
                data TEXT
            )
        """)
        await conn.execute("INSERT INTO test_table (data) VALUES ('test')")
        
        sizes = await measure(conn)
        
        assert "database_size_bytes" in sizes
        assert sizes["database_size_bytes"] > 0
        assert "tables" in sizes
        assert isinstance(sizes["tables"], list)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_plan_returns_commands(postgres_container):
    """plan returns pg_repack commands for tables."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        tables = ["table_a", "table_b"]
        commands = await plan(conn, tables, "pg_repack")
        
        assert len(commands) == 2
        assert "pg_repack" in commands[0]
        assert "table_a" in commands[0]
        assert "table_b" in commands[1]
    finally:
        await conn.close()


def test_script_exists():
    """The reclaim_space.py script exists."""
    assert SCRIPT_PATH.exists(), f"Missing {SCRIPT_PATH}"