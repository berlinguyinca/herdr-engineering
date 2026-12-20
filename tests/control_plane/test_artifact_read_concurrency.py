"""A blocked diff must not stall dashboard access checks."""

import asyncio

import asyncpg
import pytest

from herdr_engineering.control_plane.artifact_adapter import SyncArtifactAdapter
from herdr_engineering.control_plane.artifacts import ArtifactStore
from tests.control_plane._private_pg import private_postgres


def test_metadata_independent_of_blocked_diff():
    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("requires PostgreSQL")
        asyncio.run(_blocked_diff(dsn))


async def _blocked_diff(dsn):
    db = await asyncpg.connect(dsn)
    connections = []

    async def create():
        conn = await asyncpg.connect(dsn)
        connections.append(conn)
        return ArtifactStore(conn, None)

    await db.execute("""
        CREATE TABLE artifacts(artifact_id text, lifecycle text, created_by text);
        INSERT INTO artifacts VALUES ('a','active','owner');
        CREATE TABLE artifact_acl(artifact_id text, principal_id text, permissions jsonb, expires_at timestamptz);
        INSERT INTO artifact_acl VALUES ('a','member','["read"]',NULL);
        CREATE TABLE artifact_versions(version_id text, artifact_id text);
    """)
    adapter = SyncArtifactAdapter(create, independent_metadata=True, queue_timeout=0.3)
    try:
        async with db.transaction():
            await db.execute("LOCK TABLE artifact_versions IN ACCESS EXCLUSIVE MODE")
            diff = asyncio.create_task(asyncio.to_thread(adapter, "version_text_diff", "a", "v"))
            async with asyncio.timeout(4):
                while not await db.fetchval(
                    "SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted)"
                ):
                    await asyncio.sleep(0.01)
                assert await asyncio.to_thread(adapter, "lifecycle_of", "a") == "active"
                assert await asyncio.to_thread(adapter, "tombstoned_ids") == []
                assert not diff.done()
                assert await asyncio.to_thread(
                    adapter, "report_permission", "a", "member", "read", operator_member=False
                )
                revoke = asyncio.create_task(
                    asyncio.to_thread(
                        adapter,
                        "record_acl_event",
                        "revoke",
                        {"artifact_id": "a", "principal_id": "member"},
                    )
                )
                with pytest.raises(TimeoutError):
                    await asyncio.to_thread(adapter, "version_text_diff", "a", "v")
                assert not await asyncio.to_thread(
                    adapter, "report_permission", "a", "member", "read", operator_member=False
                )
                assert not diff.done()
        assert await diff is None
        await revoke
        async with db.transaction():
            await db.execute("SELECT 1 FROM artifacts FOR UPDATE")
            retract = asyncio.create_task(asyncio.to_thread(adapter, "record_retraction", "a"))
            async with asyncio.timeout(4):
                while not await db.fetchval(
                    "SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted)"
                ):
                    await asyncio.sleep(0.01)
                read = asyncio.create_task(asyncio.to_thread(adapter, "lifecycle_of", "a"))
                await asyncio.wait({read}, timeout=0.2)
        await retract
        assert await read == "retracted"
        assert await db.fetchval("SELECT count(*) FROM artifact_acl") == 0
    finally:
        adapter.close()
        await db.close()
    assert len(connections) == 2
    assert all(conn.is_closed() for conn in connections)
