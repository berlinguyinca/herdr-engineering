"""Owner-confirmed policy changes. The HTTP endpoints never launch work."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime

import asyncpg

from . import policy_classes as pc
from .bridge import PostgresSource
from .decision_inbox import DecisionDraft, DecisionInbox, ItemKind
from .project_planning import TENANT
from .redact import redact_payload, redact_text


class CatalogFull(ValueError):
    """Every live slot is taken; the text is safe to show to the operator."""

    def __init__(self):
        super().__init__("the policy catalog is full; revoke a class first")


class VersionConflict(Exception):
    pass


def check_owner(owner, keys):
    if owner is None:
        return None
    matches = [
        k
        for k, role in keys.items()
        if isinstance(k, str)
        and k.strip()
        and role == "operator"
        and "key:" + hashlib.sha256(k.encode()).hexdigest()[:12] == owner
    ]
    if len(matches) != 1:
        raise ValueError("policy_class_owner must identify one configured operator")
    return owner


def _apply(policy, operation, actor, stamp, body):
    if operation == "propose":
        if policy is not None or {"state", "created_at", "created_by", "started_at"} & body.keys():
            raise ValueError("server-managed field")
        [proposed] = pc.parse_policy_classes([{**body, "created_at": stamp, "created_by": actor}])
        if proposed.scope.is_empty():
            raise ValueError("empty scope")
        return proposed
    if policy is None:
        raise ValueError("missing proposal")
    if operation == "approve":
        if policy.state != pc.STATE_PROPOSED:
            raise ValueError("already decided")
        return replace(
            policy, state=pc.STATE_ACTIVE, window=replace(policy.window, started_at=stamp)
        )
    if operation in ("resume", "widen") and not policy.window.covers(stamp):
        raise ValueError("expired authority requires a new proposal")
    if operation == "widen":
        return pc.widen(
            policy, body["field"], body["value"], actor=actor, at=stamp, reason=body["reason"]
        )
    state = {"suspend": pc.STATE_SUSPENDED, "resume": pc.STATE_ACTIVE, "revoke": pc.STATE_REVOKED}[
        operation
    ]
    return pc.transition(policy, state, actor=actor, at=stamp)


def _rebuild(rows):
    policies = {}
    for row in rows:
        name = row["name"]
        previous, version = policies.get(name, (None, 0))
        if row["version"] != version + 1:
            raise RuntimeError("policy history gap")
        body = json.loads(row["body"])
        policy = _apply(
            previous, row["operation"], row["actor"], row["changed_at"].timestamp(), body
        )
        if policy.name != name:
            raise RuntimeError("policy identity changed")
        policies[name] = (policy, version + 1)
    return policies


def _view(policy, version, at):
    view = pc.class_view(policy, at=at)
    if policy.state == pc.STATE_PROPOSED or policy.rejected_proposal:
        view["window"] = {"seconds": policy.window.seconds, "started_at": None, "closed_at": None}
    return {**view, "version": version}


async def load_class(conn, name):
    """Call inside an admission transaction. A missing policy never confers authority."""
    if conn.is_in_transaction():
        await conn.execute("SELECT pg_advisory_xact_lock_shared($1,$2)", 127849, 1256)
    rows = await conn.fetch(
        "SELECT * FROM console_policy_change WHERE tenant_id=$1 AND name=$2 ORDER BY version",
        TENANT,
        name,
    )
    pair = _rebuild(rows).get(name)
    return pair[0] if pair else None


def _terms(policy):
    """What makes two classes the same standing approval. A widened ceiling or window keeps its identity."""
    return (
        policy.action_types,
        policy.scope,
        policy.project,
        policy.milestone,
        policy.ceiling.currency,
    )


def _renewal(table, name, at):
    """The name that renews ``name``, and whether a class there already does so.

    Renewals are ``<name>-r2``, ``-r3`` and so on. A successor still counts while it waits for the owner or its
    window is open, so asking again returns it instead of making another.
    """
    policy = table[name][0]
    suffixed = re.fullmatch(r"(.+)-r([1-9][0-9]{0,5})", name)
    stem, number = (suffixed[1], int(suffixed[2])) if suffixed else (name, 1)
    while True:
        number += 1
        suffix = f"-r{number}"
        candidate = stem[: 64 - len(suffix)] + suffix
        if candidate not in table:
            return candidate, False
        other = table[candidate][0]
        if (
            _terms(other) == _terms(policy)
            and other.state != pc.STATE_REVOKED
            and (other.state == pc.STATE_PROPOSED or other.window.covers(at))
        ):
            return candidate, True


def _renewal_body(policy, name):
    body = {
        "name": name,
        "action_types": list(policy.action_types),
        "scope": {key: list(value) for key, value in asdict(policy.scope).items() if value},
        "spend_ceiling": policy.ceiling.cap,
        "currency": policy.ceiling.currency,
        "window_seconds": policy.window.seconds,
    }
    for key in ("project", "milestone", "description"):
        if getattr(policy, key):
            body[key] = getattr(policy, key)
    return body


def renewal_offers(rows, now):
    """Approved classes that closed in the last week or close within the next one, and have no successor yet."""
    table = _rebuild(rows)
    at = now.timestamp()
    offers = []
    for name, (policy, version) in table.items():
        if policy.state != pc.STATE_ACTIVE:
            continue
        closes = policy.window.closed(at)
        if closes < at - pc.MAX_WINDOW_SECONDS or _renewal(table, name, at)[1]:
            continue
        offers.append(
            {
                "class": name,
                "version": version,
                "closes_at": closes,
                "renew": f"/api/v1/policy-classes/{name}/renew",
            }
        )
    return sorted(offers, key=lambda offer: (offer["closes_at"], offer["class"]))


async def _announce(conn, policy):
    """One inbox item per proposed class, committed with the proposal. Class names are never reused."""
    from .decision_routes import DecisionService, _snapshot

    draft = DecisionDraft(
        ItemKind.POLICY_CLASS_PROPOSAL,
        f"Review proposed policy class {policy.name}",
        "Inactive until the policy owner approves it on the policy class list.",
        policy.project or "fleet",
        policy.milestone or "policy-classes",
        context={"policy_class": policy.name},
    )
    item = DecisionInbox().submit(draft, at=datetime.now(UTC))
    await DecisionService._insert(conn, f"policy-class:{policy.name}", _snapshot(draft), item)


async def _all_rows(conn):
    return await conn.fetch(
        "SELECT * FROM console_policy_change WHERE tenant_id=$1 ORDER BY name,version", TENANT
    )


async def _require_free_slot(conn):
    # Terminal history stays auditable but cannot consume live slots.
    entries = await conn.fetch(
        """SELECT c.* FROM console_policy_change c
                WHERE c.tenant_id=$1 AND NOT EXISTS(
                    SELECT 1 FROM console_policy_change r
                    WHERE r.tenant_id=c.tenant_id AND r.name=c.name AND r.operation='revoke')
                ORDER BY c.name,c.version""",
        TENANT,
    )
    now = (await conn.fetchval("SELECT clock_timestamp()")).timestamp()
    count = sum(
        1
        for item, _ in _rebuild(entries).values()
        if item.state == pc.STATE_PROPOSED or item.window.covers(now)
    )
    if count >= pc.MAX_ENTRIES:
        raise CatalogFull()


async def _operation(conn, operation, name, actor, body, *, announce=False):
    async with conn.transaction(isolation="read_committed"):
        if operation == "list":
            rows = await _all_rows(conn)
            now = await conn.fetchval("SELECT clock_timestamp()")
            return {
                "classes": [
                    _view(policy, v, now.timestamp()) for policy, v in _rebuild(rows).values()
                ]
            }
        # Serialize operator mutations, including the first proposal for each name.
        await conn.execute("SELECT pg_advisory_xact_lock($1,$2)", 127849, 1256)
        rows = await conn.fetch(
            "SELECT * FROM console_policy_change WHERE tenant_id=$1 AND name=$2 ORDER BY version",
            TENANT,
            name,
        )
        previous, version = _rebuild(rows).get(name, (None, 0))
        if operation == "propose":
            if version:
                raise VersionConflict()
            await _require_free_slot(conn)
        elif not version or version != body["version"]:
            raise VersionConflict()
        if operation == "renew":
            if previous.state != pc.STATE_ACTIVE:
                raise ValueError("only an approved class can be renewed")
            table = _rebuild(await _all_rows(conn))
            now = (await conn.fetchval("SELECT clock_timestamp()")).timestamp()
            renewed, exists = _renewal(table, name, now)
            if exists:
                policy, current = table[renewed]
                return {**_view(policy, current, now), "created": False}
            await _require_free_slot(conn)
            # A renewal is an ordinary proposal: it waits for the owner like any other.
            operation, name, body = "propose", renewed, _renewal_body(previous, renewed)
            previous, version, extra = None, 0, {"created": True}
        else:
            extra = {}
        at = await conn.fetchval("SELECT clock_timestamp()")
        changed = _apply(previous, operation, actor, at.timestamp(), body)
        await conn.execute(
            """INSERT INTO console_policy_change(tenant_id,name,version,operation,actor,changed_at,body)
          VALUES($1,$2,$3,$4,$5,$6,$7)""",
            TENANT,
            name,
            version + 1,
            operation,
            actor,
            at,
            json.dumps(body, allow_nan=False),
        )
        if announce and operation == "propose":
            await _announce(conn, changed)
        return {**_view(changed, version + 1, at.timestamp()), **extra}


def _contains_credential(value, keys, fleet):
    if isinstance(value, dict):
        return any(_contains_credential(v, keys, fleet) for v in value.values())
    if isinstance(value, list):
        return any(_contains_credential(v, keys, fleet) for v in value)
    if not isinstance(value, str):
        return False
    if re.search(r"(?:hc[ar]_[A-Za-z0-9_-]{43}|hc[jn]_[A-Za-z0-9_-]{32})", value):
        return True
    if any(key and key in value for key in keys):
        return True
    if fleet is None:
        return False
    # Fleet provisioning emits 32 random bytes encoded as 43 URL-safe
    # characters. A prefix or suffix must never hide one in metadata.
    if fleet.host_for_token(value):
        return True
    for part in re.findall(r"[A-Za-z0-9_-]+", value):
        if fleet.host_for_token(part):
            return True
        if len(part) > 43 and any(
            fleet.host_for_token(part[i : i + 43]) for i in range(len(part) - 42)
        ):
            return True
    return False


def _validate(operation, body, keys, fleet=None):
    if (
        not isinstance(body, dict)
        or _contains_credential(body, keys, fleet)
        or redact_payload(body) != body
        or redact_text(json.dumps(body)) != json.dumps(body)
    ):
        raise ValueError("invalid policy payload")
    if operation == "propose":
        return
    expected = {"version"}
    if operation in {"approve", "resume", "widen"}:
        expected.add("confirmed")
        if body.get("confirmed") is not True:
            raise ValueError("confirmation required")
    if operation == "widen":
        expected.update({"field", "reason", "value"})
    if set(body) != expected or type(body["version"]) is not int or body["version"] <= 0:
        raise ValueError("invalid version")


def route(handler, server, parts):
    if (
        not server._keys
        or len(handler.headers.get_all("X-API-Key") or []) != 1
        or not handler.headers.get("X-API-Key", "").strip()
        or handler._role() != "operator"
    ):
        return handler._deny(403, "authenticated operator required")
    if "?" in handler.path:
        return handler._deny(400, "unsupported filter")
    actor = handler._principal()["id"]
    body = {}
    name = None
    if handler.command == "GET" and not parts:
        operation = "list"
    elif handler.command == "POST" and not parts:
        operation = "propose"
    elif (
        handler.command == "POST"
        and len(parts) == 2
        and parts[1] in {"approve", "suspend", "resume", "revoke", "widen", "renew"}
    ):
        name, operation = parts
        # Stopping and proposing are open to every operator. Granting authority is the owner's.
        if operation not in ("suspend", "renew") and (
            not server.policy_class_owner or actor != server.policy_class_owner
        ):
            return handler._deny(403, "owner confirmation required")
    else:
        return handler._deny(404, "not found")
    try:
        if operation != "list":
            body = handler._read_json(limit=32768)
            credentials = set(server._keys)
            if server.ci_fix is not None:
                credentials.add(server.ci_fix_config["agent_api_key"])
            _validate(
                operation,
                body,
                credentials,
                server.fleet_config.current() if server.fleet_config else None,
            )
            if operation == "propose":
                name = body.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
                raise ValueError("invalid class name")
        source = server.repo._durable_history
        if source is None:
            return handler._json({"error": "policy storage unavailable"}, 503)

        async def execute():
            if isinstance(source, PostgresSource):
                if source._conn is None or source._conn.is_closed():
                    if not source._dsn:
                        raise RuntimeError("policy storage unavailable")
                    source._conn = await asyncpg.connect(source._dsn, timeout=5)
                return await _operation(source._conn, operation, name, actor, body, announce=True)
            pool = await source._get_pool()
            async with pool.acquire(timeout=5) as conn:
                return await _operation(conn, operation, name, actor, body, announce=True)

        if isinstance(source, PostgresSource):
            with source._query_lock:
                result = source._run(execute())
        else:
            result = source.run(execute())
    except VersionConflict:
        return handler._json({"error": "reload the current policy version"}, 409)
    except CatalogFull as exc:
        return handler._json({"error": str(exc)}, 409)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return handler._json({"error": "invalid class or transition"}, 400)
    except Exception:
        return handler._json({"error": "policy storage unavailable"}, 503)
    return handler._json(result, 201 if operation == "propose" or result.get("created") else 200)
