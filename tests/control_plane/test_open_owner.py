"""Operator adoption of artifacts created on a keyless listener."""

import asyncio

import asyncpg
import pytest

from herdr_engineering.control_plane.open_owner import LEGACY_OWNER, migrate, operator_id
from tests.control_plane._private_pg import private_postgres


def test_adoption_preserves_other_owners_and_rolls_back_on_grant_conflicts():
    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("needs PostgreSQL")
        asyncio.run(exercise(dsn))


async def exercise(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("""
            CREATE TABLE artifacts(artifact_id text PRIMARY KEY, created_by text);
            CREATE TABLE artifact_acl(artifact_id text, principal_id text, granted_by text,
                PRIMARY KEY(artifact_id, principal_id));
        """)
        owner = operator_id("test-operator")
        await conn.execute(
            "INSERT INTO artifacts VALUES ('old',$1),('other','member:alice')", LEGACY_OWNER
        )
        await conn.execute(
            "INSERT INTO artifact_acl VALUES ('old',$1,$1),('other',$1,'member:alice')",
            LEGACY_OWNER,
        )
        assert await migrate(conn, owner, apply=False) == 1
        assert (
            await conn.fetchval("SELECT created_by FROM artifacts WHERE artifact_id='old'")
            == LEGACY_OWNER
        )
        await conn.execute("INSERT INTO artifact_acl VALUES ('old',$1,'grantor')", owner)
        with pytest.raises(ValueError, match="conflict"):
            await migrate(conn, owner, apply=True)
        assert (
            await conn.fetchval("SELECT created_by FROM artifacts WHERE artifact_id='old'")
            == LEGACY_OWNER
        )
        await conn.execute("DELETE FROM artifact_acl WHERE principal_id=$1", owner)
        assert await migrate(conn, owner, apply=True) == 1
        assert await migrate(conn, owner, apply=True) == 0
        assert (
            await conn.fetchval("SELECT created_by FROM artifacts WHERE artifact_id='old'") == owner
        )
        assert (
            await conn.fetchval("SELECT principal_id FROM artifact_acl WHERE artifact_id='old'")
            == owner
        )
        assert (
            await conn.fetchval("SELECT created_by FROM artifacts WHERE artifact_id='other'")
            == "member:alice"
        )
        assert (
            await conn.fetchval("SELECT principal_id FROM artifact_acl WHERE artifact_id='other'")
            == LEGACY_OWNER
        )
    finally:
        await conn.close()


def test_legacy_identity_is_derived_from_empty_key_only():
    from herdr_engineering.control_plane.assistant_adapters import resource_principal
    from herdr_engineering.control_plane.open_owner import _identity

    assert _identity("") == LEGACY_OWNER == resource_principal({}, "open-listener")
    with pytest.raises(ValueError):
        operator_id("")
