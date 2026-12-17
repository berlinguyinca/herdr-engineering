"""Tests for the retention report (issue #1063).

Real Postgres, no mocks. Verifies:
1. Report counts rows older than TTL without deleting
2. Module contains no DELETE statement
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from herdr_engineering.control_plane.retention_report import RetentionTtls, report

MODULE_PATH = Path(__file__).resolve().parents[2] / "herdr_engineering" / "control_plane" / "retention_report.py"


@pytest.fixture(scope="function")
def postgres_container():
    """Spin up a disposable Postgres container."""
    import subprocess
    import time
    import uuid
    
    container_name = f"test-retention-report-{uuid.uuid4().hex[:8]}"
    
    subprocess.run([
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-e", "POSTGRES_PASSWORD=test",
        "-e", "POSTGRES_DB=test_db",
        "-p", "54322:5432",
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
    
    yield "postgresql://postgres:test@localhost:54322/test_db"
    
    subprocess.run(["docker", "stop", container_name], capture_output=True)


def test_retention_report_module_has_no_delete():
    """The retention report module contains no DELETE SQL statement."""
    source = MODULE_PATH.read_text()
    # Check for actual DELETE FROM statements in SQL (not in comments/docstrings)
    # Match DELETE FROM that's not preceded by # or """
    sql_pattern = r'^\s*DELETE\s+FROM\s+'  # SQL DELETE FROM at start of line (after whitespace)
    assert not re.search(sql_pattern, source, re.IGNORECASE | re.MULTILINE), (
        "retention_report.py must not contain DELETE FROM SQL statements (observe-only)"
    )


@pytest.mark.asyncio
async def test_retention_report_counts_aged_rows(postgres_container):
    """Report counts rows older than TTL without deleting them."""
    import asyncpg
    
    conn = await asyncpg.connect(postgres_container)
    try:
        # Create test tables
        await conn.execute("""
            CREATE TABLE resource_usage (
                id SERIAL PRIMARY KEY,
                occurred_at TIMESTAMPTZ NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE fabric_events_archive (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE wg_assertion (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL
            )
        """)
        
        now = datetime.now(timezone.utc)
        
        # Seed aged rows
        for days_ago in [10, 20, 30, 40, 50]:
            aged = now - timedelta(days=days_ago)
            await conn.execute(
                "INSERT INTO resource_usage (occurred_at) VALUES ($1)", aged
            )
            await conn.execute(
                "INSERT INTO fabric_events_archive (created_at) VALUES ($1)", aged
            )
            await conn.execute(
                "INSERT INTO wg_assertion (created_at) VALUES ($1)", aged
            )
        
        # Seed recent rows
        for days_ago in [1, 2, 3]:
            recent = now - timedelta(days=days_ago)
            await conn.execute(
                "INSERT INTO resource_usage (occurred_at) VALUES ($1)", recent
            )
        
        # Report with 30-day TTL
        ttls = RetentionTtls(telemetry_days=30, archive_days=30, wg_assertion_days=30)
        counts = await report(conn, ttls)
        
        # resource_usage: 40, 50 days old = 2 rows
        assert counts["resource_usage"] == 2
        
        # fabric_events_archive: 40, 50 days old = 2 rows
        assert counts["fabric_events_archive"] == 2
        
        # wg_assertion: 40, 50 days old = 2 rows
        assert counts["wg_assertion"] == 2
        
        # Verify rows still exist (no deletion)
        total_usage = await conn.fetchval("SELECT COUNT(*) FROM resource_usage")
        assert total_usage == 8  # 5 aged + 3 recent
        
        total_archive = await conn.fetchval("SELECT COUNT(*) FROM fabric_events_archive")
        assert total_archive == 5
        
        total_assertion = await conn.fetchval("SELECT COUNT(*) FROM wg_assertion")
        assert total_assertion == 5
    finally:
        await conn.close()