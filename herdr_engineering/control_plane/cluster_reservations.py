"""Development-fleet Slurm capacity ledger. No shell, dispatch or credential operations."""

from __future__ import annotations

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import asyncpg

from .project_planning import TENANT
from .redact import redact_text

RESOURCES = ("cpus", "gpus", "memory_mib")
PACIFIC = ZoneInfo("America/Los_Angeles")
LIMITS = {"cpus": 1_000_000, "gpus": 100_000, "memory_mib": 2**31 - 1, "global_jobs": 100_000}


class Conflict(Exception):
    pass


def _number(key, value, minimum=0):
    if type(value) is not int or not minimum <= value <= LIMITS[key]:
        raise ValueError("invalid capacity")
    return value


def _cluster(name):
    if (
        not isinstance(name, str)
        or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,31}", name)
        or redact_text(name) != name
    ):
        raise ValueError("invalid cluster alias")


def validate(policy):
    if not isinstance(policy, dict) or set(policy) != {"global_jobs", "clusters"}:
        raise ValueError("invalid policy")
    _number("global_jobs", policy["global_jobs"])
    clusters = policy["clusters"]
    if not isinstance(clusters, dict) or len(clusters) > 16:
        raise ValueError("invalid cluster set")
    for name, cap in clusters.items():
        _cluster(name)
        if (
            not isinstance(cap, dict)
            or set(cap) != {*RESOURCES, "window"}
            or cap["window"] not in ("always", "night")
        ):
            raise ValueError("invalid reservation")
        for k in RESOURCES:
            _number(k, cap[k])
    return policy


def open_at(window: str, when: datetime) -> bool:
    return window == "always" or (window == "night" and 1 <= when.astimezone(PACIFIC).hour < 5)


async def _lock(conn):
    await conn.execute("SELECT pg_advisory_xact_lock(1125,hashtext($1))", TENANT)


async def _current(conn):
    row = await conn.fetchrow(
        "SELECT revision,policy FROM console_capacity_policy WHERE tenant=$1 ORDER BY revision DESC LIMIT 1",
        TENANT,
    )
    if not row:
        return 0, {"global_jobs": 0, "clusters": {}}
    return row["revision"], validate(json.loads(row["policy"]))


async def _usage(conn):
    rows = await conn.fetch(
        """SELECT cluster,count(*) AS jobs,sum(cpus) AS cpus,sum(gpus) AS gpus,sum(memory_mib) AS memory_mib
                       FROM console_cluster_hold WHERE tenant=$1 AND released_at IS NULL GROUP BY cluster""",
        TENANT,
    )
    return {row["cluster"]: {key: row[key] for key in ("jobs", *RESOURCES)} for row in rows}


async def reserve(
    conn: asyncpg.Connection, cluster: str, operation: str, *, cpus: int, gpus: int, memory_mib: int
) -> bool:
    """One committed hold per unique operation. A retry never grants a second launch."""
    if conn.is_in_transaction():
        raise RuntimeError("independent transaction required")
    _cluster(cluster)
    if (
        not isinstance(operation, str)
        or not re.fullmatch("[A-Za-z0-9_-]{1,128}", operation)
        or redact_text(operation) != operation
    ):
        raise ValueError("invalid operation")
    required = {
        "cpus": _number("cpus", cpus, 1),
        "gpus": _number("gpus", gpus),
        "memory_mib": _number("memory_mib", memory_mib, 1),
    }
    async with conn.transaction(isolation="read_committed"):
        await _lock(conn)
        version, policy = await _current(conn)
        cap = policy["clusters"].get(cluster)
        if not cap or not open_at(cap["window"], await conn.fetchval("SELECT clock_timestamp()")):
            return False
        usage = await _usage(conn)
        if sum(row["jobs"] for row in usage.values()) >= policy["global_jobs"]:
            return False
        if any(usage.get(cluster, {}).get(k, 0) + required[k] > cap[k] for k in RESOURCES):
            return False
        return bool(
            await conn.fetchval(
                """INSERT INTO console_cluster_hold(tenant,operation,cluster,revision,cpus,gpus,memory_mib)
            VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING RETURNING true""",
                TENANT,
                operation,
                cluster,
                version,
                cpus,
                gpus,
                memory_mib,
            )
        )


async def release(conn: asyncpg.Connection, operation: str) -> bool:
    if conn.is_in_transaction():
        raise RuntimeError("independent transaction required")
    async with conn.transaction(isolation="read_committed"):
        await _lock(conn)
        return bool(
            await conn.fetchval(
                """UPDATE console_cluster_hold SET released_at=clock_timestamp()
              WHERE tenant=$1 AND operation=$2 AND released_at IS NULL RETURNING true""",
                TENANT,
                operation,
            )
        )


async def snapshot(conn: asyncpg.Connection) -> dict:
    """The policy in force and its outstanding holds, read together."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        revision, policy = await _current(conn)
        return {"revision": revision, "policy": policy, "usage": await _usage(conn)}


async def _view(conn, operator, actor, command):
    async with conn.transaction(isolation="read_committed"):
        await _lock(conn)
        revision, policy = await _current(conn)
        if command is not None:
            if (
                not operator
                or not isinstance(command, dict)
                or set(command) != {"policy", "confirmed", "expected_revision"}
                or command["confirmed"] is not True
                or type(command["expected_revision"]) is not int
            ):
                raise ValueError("invalid change")
            if revision != command["expected_revision"]:
                raise Conflict()
            before = policy
            policy = validate(command["policy"])
            revision += 1
            await conn.execute(
                """INSERT INTO console_capacity_policy(tenant,revision,actor,previous,policy)
                    VALUES($1,$2,$3,$4,$5)""",
                TENANT,
                revision,
                actor,
                json.dumps(before),
                json.dumps(policy),
            )
        result = {"revision": revision, "policy": policy, "usage": await _usage(conn)}
        if operator:
            rows = await conn.fetch(
                """SELECT revision,actor,changed_at,previous,policy FROM console_capacity_policy
                          WHERE tenant=$1 ORDER BY revision DESC LIMIT 20""",
                TENANT,
            )
            result["audit"] = [
                {
                    "revision": r["revision"],
                    "actor": r["actor"],
                    "at": r["changed_at"].isoformat(),
                    "before": json.loads(r["previous"]),
                    "after": json.loads(r["policy"]),
                }
                for r in rows
            ]
        return result


def route(handler, server):
    operator = handler._role() == "operator"
    if (
        not server._keys
        or len(handler.headers.get_all("X-API-Key") or []) != 1
        or not handler.headers.get("X-API-Key", "").strip()
        or (not operator and (handler._role() != "viewer" or handler.command != "GET"))
    ):
        return handler._deny(403, "authenticated scheduler access required")
    if "?" in handler.path or handler.command not in ("GET", "POST"):
        return handler._deny(400, "unsupported capacity request")
    source = server.repo._durable_history
    if not callable(getattr(source, "_get_pool", None)):
        return handler._deny(503, "capacity storage unavailable")
    actor = handler._principal()["id"]
    command = handler._read_json(limit=8192) if handler.command == "POST" else None
    if handler.command == "POST":
        try:
            policy = validate(command["policy"])
            keys = set(server._keys)
            if server.ci_fix is not None:
                keys.add(server.ci_fix_config["agent_api_key"])
            if any(secret and secret in name for name in policy["clusters"] for secret in keys):
                raise ValueError("invalid alias")
        except (KeyError, ValueError, TypeError):
            return handler._json({"error": "invalid capacity change"}, 400)

    async def execute():
        pool = await source._get_pool()
        async with pool.acquire(timeout=5) as conn:
            return await _view(conn, operator, actor, command)

    try:
        result = source.run(execute())
    except Conflict:
        return handler._json({"error": "capacity revision changed"}, 409)
    except (TypeError, ValueError):
        return handler._json({"error": "invalid capacity change"}, 400)
    except Exception:
        return handler._json({"error": "capacity storage unavailable"}, 503)
    return handler._json(result)
