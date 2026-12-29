"""Adopt artifacts created by the open operator before enabling API keys (#986)."""

import argparse
import asyncio
import hashlib
import os
import sys

import asyncpg


def _identity(key: str) -> str:
    """Match the ACL principal format for both open and keyed operators."""
    return "api-key:" + hashlib.sha256(key.encode()).hexdigest()[:16] + ":operator"


LEGACY_OWNER = _identity("")


def operator_id(key: str) -> str:
    if not key or not key.strip() or not key.isascii() or not key.isprintable():
        raise ValueError("invalid operator key")
    return _identity(key)


async def migrate(conn: asyncpg.Connection, destination: str, *, apply: bool) -> int:
    """Move only the anonymous owner's records. Leave historical attribution intact."""
    if not destination or destination == LEGACY_OWNER:
        raise ValueError("invalid migration destination")
    async with conn.transaction(isolation="serializable", readonly=not apply):
        if apply:
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("LOCK TABLE artifacts, artifact_acl IN SHARE ROW EXCLUSIVE MODE")
        count = await conn.fetchval(
            "SELECT count(*) FROM artifacts WHERE created_by=$1", LEGACY_OWNER
        )
        conflict = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT FROM artifacts a JOIN artifact_acl old USING (artifact_id)
                JOIN artifact_acl dest USING (artifact_id)
                WHERE a.created_by=$1 AND old.principal_id=$1 AND dest.principal_id=$2
            )
        """,
            LEGACY_OWNER,
            destination,
        )
        if conflict:
            raise ValueError("ACL conflict on an affected artifact")
        if apply and count:
            await conn.execute(
                """
                UPDATE artifact_acl acl SET principal_id=$2 FROM artifacts a
                WHERE a.artifact_id=acl.artifact_id AND a.created_by=$1 AND acl.principal_id=$1
            """,
                LEGACY_OWNER,
                destination,
            )
            await conn.execute(
                "UPDATE artifacts SET created_by=$2 WHERE created_by=$1", LEGACY_OWNER, destination
            )
        return count


async def run(args: argparse.Namespace) -> None:
    from ..cli import _load_cp_fleet_config

    _, cp = _load_cp_fleet_config(args.fleet_config)
    key = os.environ.get(args.to_key_env, "")
    destination = operator_id(key)
    if (cp.get("api_keys") or {}).get(key) != "operator" or not cp.get("pg_dsn"):
        raise ValueError("the fleet file must configure this operator and database")
    conn = await asyncpg.connect(cp["pg_dsn"], timeout=10)
    try:
        count = await migrate(conn, destination, apply=args.apply)
    finally:
        await conn.close()
    print(f"{'adopted' if args.apply else 'would adopt'} {count} legacy artifacts")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fleet-config", required=True)
    parser.add_argument("--to-key-env", required=True)
    parser.add_argument("--apply", action="store_true", help="commit the ownership transfer")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as exc:
        print(
            f"Adoption failed ({type(exc).__name__}). Check operator, database and ACL conflicts.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
