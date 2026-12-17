"""Tests for the idempotent usage rollup writer (issue #1046).

Real Postgres, no mocks. Tests:
1. Applying the same event twice leaves totals equal to one application
2. Two concurrent applies of one id count it once
3. Totals after detail deletion still reflect applied events
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.inspector_rollup import apply_event

MIGRATION_DIR = str(Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations")


@pytest.fixture
async def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    
    container_name = f"test-rollup-{asyncio.get_event_loop().time()}".replace(".", "-")
    
    # Start container
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54321:5432",
        "postgres:16-alpine"
    ], check=True)
    
    # Wait for ready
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
    
    yield "postgresql://postgres:test@localhost:54321/test_db"
    
    # Cleanup
    subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.mark.asyncio
async def test_rollup_idempotent_on_event_id(postgres_container):
    """Applying one event_id twice leaves rollup totals equal to one application."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Apply migrations
        migrator = Migrator(conn)
        await migrator.apply(MIGRATION_DIR)
        
        event = {
            "event_id": "evt-001",
            "occurred_at": "2026-12-17T10:00:00Z",
            "session_id": "session-abc",
            "agent_id": "agent-xyz",
            "model": "claude-sonnet-4.5",
            "tool": "read",
            "kind": "tool_call",
            "tokens_in": 100,
            "tokens_out": 50,
            "cost_usd": 0.001,
            "latency_ms": 200,
            "first_token_ms": 150,
        }
        
        # First application
        applied = await apply_event(conn, event)
        assert applied is True
        
        # Second application (same event_id)
        applied = await apply_event(conn, event)
        assert applied is False
        
        # Check rollup
        row = await conn.fetchrow("""
            SELECT events, tokens_in, tokens_out, cost_usd
            FROM inspector_rollup
            WHERE day = '2026-12-17' AND session_id = 'session-abc'
        """)
        
        assert row["events"] == 1
        assert row["tokens_in"] == 100
        assert row["tokens_out"] == 50
        assert float(row["cost_usd"]) == pytest.approx(0.001)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_rollup_concurrent_same_event_counts_once(postgres_container):
    """Two concurrent applies of one id count it once."""
    import asyncpg
    
    conn1 = await asyncpg.connect(postgres_container)
    conn2 = await asyncpg.connect(postgres_container)
    try:
        # Apply migrations
        migrator = Migrator(conn1)
        await migrator.apply(MIGRATION_DIR)
        
        event = {
            "event_id": "evt-concurrent",
            "occurred_at": "2026-12-17T11:00:00Z",
            "session_id": "session-123",
            "agent_id": "agent-456",
            "model": "claude-opus-4.5",
            "tool": "write",
            "kind": "tool_call",
            "tokens_in": 200,
            "tokens_out": 100,
            "cost_usd": 0.002,
        }
        
        # Concurrent applies
        async def apply_concurrently(c):
            return await apply_event(c, event)
        
        results = await asyncio.gather(
            apply_concurrently(conn1),
            apply_concurrently(conn2),
            return_exceptions=True
        )
        
        # At least one should succeed, the other should see it as duplicate or fail
        successes = [r for r in results if r is True]
        assert len(successes) >= 1
        
        # Check rollup - should count once
        row = await conn1.fetchrow("""
            SELECT events FROM inspector_rollup
            WHERE day = '2026-12-17' AND session_id = 'session-123'
        """)
        
        assert row["events"] == 1
    finally:
        await conn1.close()
        await conn2.close()


@pytest.mark.asyncio
async def test_rollup_survives_detail_deletion(postgres_container):
    """Rollup totals after detail deletion still reflect applied events."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Apply migrations
        migrator = Migrator(conn)
        await migrator.apply(MIGRATION_DIR)
        
        event = {
            "event_id": "evt-survive",
            "occurred_at": "2026-12-17T12:00:00Z",
            "session_id": "session-survive",
            "agent_id": "agent-survive",
            "model": "claude-haiku-4.5",
            "tool": "bash",
            "kind": "tool_call",
            "tokens_in": 50,
            "tokens_out": 25,
            "cost_usd": 0.0005,
        }
        
        # Apply event
        await apply_event(conn, event)
        
        # Simulate detail deletion (insert + delete from inspector_events)
        await conn.execute("""
            INSERT INTO inspector_events (event_id, day, detail)
            VALUES ($1, '2026-12-17', $2)
        """, event["event_id"], '{"test": true}')
        
        await conn.execute("""
            DELETE FROM inspector_events
            WHERE event_id = $1
        """, event["event_id"])
        
        # Rollup should still have the totals
        row = await conn.fetchrow("""
            SELECT events, tokens_in FROM inspector_rollup
            WHERE day = '2026-12-17' AND session_id = 'session-survive'
        """)
        
        assert row["events"] == 1
        assert row["tokens_in"] == 50
    finally:
        await conn.close()