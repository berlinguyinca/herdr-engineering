"""Internal adapter for authorized handoff evidence. Never accept grants from a client."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

import asyncpg

from .decision_inbox import DecisionDraft, DecisionInbox, EscalationReason, ItemKind
from .decision_routes import DecisionService, _snapshot
from .handoffs import _HARNESS, _ID, _TRANSITIONS, HandoffRegistry
from .project_planning import TENANT
from .redact import redact_text

TERMINAL = {"done", "declined", "failed", "cancelled", "expired"}
COMMON = TERMINAL | {"accepted", "running", "blocked"}
PATHS = {
    "agar": {"scheduled": "accepted", "started": "running", "refused": "declined"},
    "muse": {"in_progress": "running", "completed": "done", "rejected": "declined"},
    "autospec": {},
}
WHERE = " WHERE tenant=$1 AND path=$2 AND dispatch=$3 AND attempt=$4"
TTL_MS = 60_000


def normalize(path: str, state: str) -> str | None:
    if path not in PATHS:
        raise ValueError("unknown evidence path")
    return PATHS[path].get(state, state if state in COMMON else None)


def _ref(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch("[A-Za-z0-9_-]{1,128}", value)
        or redact_text(value) != value
    ):
        raise ValueError("expected opaque reference")
    return value


@dataclass(frozen=True)
class Attempt:
    path: str
    dispatch: str
    attempt: int
    task_ref: str
    sender: str
    recipient: str
    project: str
    milestone: str
    threshold_seconds: int | None = None

    def __post_init__(self):
        if self.threshold_seconds is None:
            object.__setattr__(self, "threshold_seconds", 1800 if self.path == "autospec" else 900)
        for value in (
            self.dispatch,
            self.task_ref,
            self.sender,
            self.recipient,
            self.project,
            self.milestone,
        ):
            _ref(value)
        if self.path not in PATHS or type(self.attempt) is not int or not 1 <= self.attempt < 2**31:
            raise ValueError("invalid path or attempt")
        if type(self.threshold_seconds) is not int or not 1 <= self.threshold_seconds <= 86400:
            raise ValueError("invalid threshold")

    @property
    def key(self):
        return TENANT, self.path, self.dispatch, self.attempt


def _time(value, now):
    if type(value) is not int or not 0 <= value <= int(now.timestamp() * 1000):
        raise ValueError("invalid observation time")
    return value


class PrivateMuseRegistry(HandoffRegistry):
    """Adapter-only status registry. Never shares the web repository or its SSE listeners."""

    def __init__(self, *, snapshot=None, now=None):
        from .repo import ControlPlaneRepo

        repo = ControlPlaneRepo()
        if snapshot is not None:
            repo.import_state(snapshot)
        super().__init__(repo, now=now)
        self._pending = {}

    def create(self, body, actor):
        with self.repo._event_lock:
            if isinstance(body, dict) and body.get("handoff_id") in self._pending:
                raise ValueError("registration in progress")
            return super().create(body, actor)


def _registry_binding(fingerprint, sender, recipient):
    return hashlib.sha256(
        json.dumps([fingerprint, sender, recipient], separators=(",", ":")).encode()
    ).hexdigest()


class Router:
    """Server-only. Source adapters resolve current scope and authenticate actors on each call."""

    def __init__(self, conn: asyncpg.Connection, *, notify=None):
        self.conn = conn
        self.notify = notify

    @asynccontextmanager
    async def _write(self):
        if self.conn.is_in_transaction():
            raise RuntimeError("evidence must commit independently")
        async with self.conn.transaction(isolation="read_committed"):
            yield
        if self.notify:
            self.notify(
                {
                    "entity_type": "decision_inbox",
                    "entity_id": "dispatches",
                    "event_type": "DispatchSnapshotChanged",
                    "payload": {},
                    "sequence": 0,
                }
            )

    @staticmethod
    def handoff_id(key):
        if key.path != "muse":
            raise ValueError("not a Muse dispatch")
        return f"muse:{key.dispatch}:{key.attempt}"

    async def dispatch_muse(self, key, source_event, sent_ms, registry, request, actor, principals):
        """A trusted adapter supplies the server's current opaque agent-to-principal mapping."""
        if not isinstance(registry, PrivateMuseRegistry):
            raise PermissionError("private registry required")
        name = self.handoff_id(key)
        if (
            not isinstance(principals, dict)
            or not isinstance(principals.get(key.sender), str)
            or not isinstance(principals.get(key.recipient), str)
            or not principals.get(key.sender).strip()
            or not principals.get(key.recipient).strip()
            or actor.get("id") != principals[key.sender]
            or actor.get("authenticated_by") != "api_key"
        ):
            raise PermissionError("authenticated sender and bound recipient required")
        if (
            not isinstance(request, dict)
            or not _ID.fullmatch(name)
            or any(
                not isinstance(request.get(field), str) or request[field] not in _HARNESS
                for field in ("source_harness", "target_harness")
            )
            or not isinstance(request.get("goal"), str)
            or not request["goal"].strip()
            or len(request["goal"]) > 12000
        ):
            raise ValueError("expected a valid handoff name, supported harnesses and bounded goal")
        sender, recipient = principals[key.sender], principals[key.recipient]
        body = {
            **request,
            "handoff_id": name,
            "source_agent_id": key.sender,
            "target_agent_id": key.recipient,
        }
        from .handoffs import handoff_fingerprint

        fingerprint = handoff_fingerprint(body)
        # Keep the reviewed request with its owner. The local registry needs
        # status identities only, never the actual task body or context.
        status = {
            field: body[field]
            for field in (
                "handoff_id",
                "source_agent_id",
                "target_agent_id",
                "source_harness",
                "target_harness",
            )
        }
        status["goal"] = "Private dispatch"
        status["provenance"] = {"request_fingerprint": fingerprint}
        reservation = (key, source_event, sent_ms, fingerprint, sender, recipient)
        with registry.repo._event_lock:
            if name in registry._pending:
                if registry._pending[name] != reservation:
                    registry._pending[name] = None
                    raise ValueError("conflicting dispatch replay")
                return False
            existing = registry.get(name) is not None or bool(
                registry.repo._events.get(("handoff", name))
            )
            registry._pending[name] = reservation
        try:
            fresh = await self.send(
                key, source_event, sent_ms, request_fingerprint=fingerprint, replay_only=existing
            )
        except BaseException:
            with registry.repo._event_lock:
                registry._pending.pop(name, None)
            raise
        with registry.repo._event_lock:
            conflicted = registry._pending.pop(name) is None
            if not conflicted:
                if not fresh:
                    return False
                row, duplicate = registry.create(status, actor)
                if duplicate:
                    return False
        if conflicted:
            async with self._write():
                head = await self._head(key)
                if head and head["attempt"] == key.attempt:
                    await self.conn.execute(
                        "UPDATE console_router_attempt SET conflicted=true" + WHERE, *key.key
                    )
                    await self._visibility(head["decision_id"], None)
            raise ValueError("conflicting dispatch replay")
        async with self._write():
            current = await self._current(key)
            if (
                current["conflicted"]
                or current["request_fingerprint"] != fingerprint
                or current["checked_ms"] is not None
                or current["registry_fingerprint"] is not None
            ):
                return False
            await self.conn.execute(
                "UPDATE console_router_attempt SET registry_fingerprint=$5" + WHERE,
                *key.key,
                _registry_binding(row["fingerprint"], sender, recipient),
            )
        return True

    async def sync_muse(self, key, registry, *, allowed, authorized_ms: int, principals=None):
        """Read an authoritative local registry, never a caller-supplied history."""
        if not isinstance(registry, PrivateMuseRegistry):
            raise PermissionError("private registry required")
        async with self._write():
            locked = await self._head(key)
            if not locked or locked["attempt"] != key.attempt:
                return {"state": "unknown"}
            if json.loads(locked["binding"]) != asdict(key):
                raise PermissionError("attempt mismatch")
            binding = locked
            now = await self.conn.fetchval("SELECT clock_timestamp()")
            stamp = _time(authorized_ms, now)
            prior = locked["checked_ms"]
            if (
                allowed is True
                and prior is not None
                and (stamp < prior or (stamp == prior and not locked["visible_until"]))
            ):
                raise ValueError("outdated authorization")
            if allowed is not True:
                return await self._refresh(key, locked, False, stamp)
            if not locked["registry_fingerprint"]:
                # Dispatch is durable but registration may still be in flight.
                return {"state": "unknown"}
            if stamp + TTL_MS <= int(now.timestamp() * 1000):
                return await self._refresh(key, locked, False, stamp)
            name = self.handoff_id(key)
            with registry.repo._event_lock:
                row = registry.get(name)
                stream = list(registry.repo._events.get(("handoff", name), ()))
            now = await self.conn.fetchval("SELECT clock_timestamp()")
            if (
                not isinstance(row, dict)
                or not isinstance(principals, dict)
                or not isinstance(row.get("fingerprint"), str)
                or not all(
                    isinstance(row.get(field), dict) for field in ("source", "target", "created_by")
                )
                or not isinstance(row.get("history"), list)
            ):
                return await self._refresh(key, locked, False, stamp)
            principals = dict(principals)
            if not isinstance(principals.get(key.sender), str) or not isinstance(
                principals.get(key.recipient), str
            ):
                return await self._refresh(key, locked, False, stamp)
            from .handoffs import handoff_fingerprint

            registration = {
                "handoff_id": name,
                "source_agent_id": key.sender,
                "target_agent_id": key.recipient,
                "source_harness": row["source"].get("harness"),
                "target_harness": row["target"].get("harness"),
                "goal": "Private dispatch",
                "provenance": {"request_fingerprint": locked["request_fingerprint"]},
            }
            if not all(
                isinstance(registration[field], str) and registration[field] in _HARNESS
                for field in ("source_harness", "target_harness")
            ):
                return await self._refresh(key, locked, False, stamp)
            verified = handoff_fingerprint(registration)
            binding_id = _registry_binding(
                verified, principals[key.sender], principals[key.recipient]
            )
            if (
                not self._complete(
                    stream,
                    name,
                    row.get("fingerprint"),
                    locked["sent_ms"],
                    int(now.timestamp() * 1000),
                )
                or row["fingerprint"] != verified
                or row.get("goal") != registration["goal"]
                or row.get("provenance") != {"request_fingerprint": locked["request_fingerprint"]}
                or stream[0]["payload"].get("provenance") != row["provenance"]
                or binding_id != locked["registry_fingerprint"]
                or row["source"].get("agent_id") != key.sender
                or row["target"].get("agent_id") != key.recipient
                or not principals.get(key.sender)
                or not principals.get(key.recipient)
                or row["created_by"].get("authenticated_by") != "api_key"
                or row["created_by"].get("id") != principals[key.sender]
            ):
                return await self._refresh(key, locked, False, stamp)
            events = stream[1:]
            # The registry uses a separate display clock while live. Replay uses
            # the durable source timestamp, so use the journal on both paths.
            if len(events) != len(row["history"]) - 1:
                return await self._refresh(key, locked, False, stamp)
            observed = {}
            for seq, event in enumerate(row["history"]):
                if not isinstance(event, dict) or not isinstance(event.get("state"), str):
                    return await self._refresh(key, locked, False, stamp)
                state = event["state"]
                if not normalize("muse", state):
                    continue
                actor = event.get("actor") or {}
                if (
                    not isinstance(actor, dict)
                    or actor.get("id") != principals[key.recipient]
                    or actor.get("authenticated_by") != "api_key"
                ):
                    return await self._refresh(key, locked, False, stamp)
                durable = events[seq - 1]
                if (
                    durable["payload"].get("to") != state
                    or durable["payload"].get("actor") != actor
                ):
                    return await self._refresh(key, locked, False, stamp)
                try:
                    occurred = datetime.fromisoformat(durable.get("source_timestamp"))
                    if occurred.utcoffset() is None:
                        raise ValueError("expected timezone")
                    occurred_ms = int(occurred.timestamp() * 1000)
                except (ValueError, TypeError, OSError, OverflowError):
                    return await self._refresh(key, locked, False, stamp)
                ref = "registry-" + hashlib.sha256(durable["event_id"].encode()).hexdigest()
                if ref == binding["source_event"]:
                    return await self._refresh(key, locked, False, stamp)
                observed[ref] = (normalize("muse", state), occurred_ms)

            now = await self.conn.fetchval("SELECT clock_timestamp()")
            retained = await self.conn.fetch(
                "SELECT source_event,state,occurred_ms FROM console_router_receipt" + WHERE,
                *key.key,
            )
            # A stale registry must never extend the visibility of a newer
            # attempt history. Compare the entire prefix, not only its length.
            if (
                locked["registry_fingerprint"] != binding_id
                or any(
                    observed.get(r["source_event"]) != (r["state"], r["occurred_ms"])
                    for r in retained
                )
                or any(
                    t < locked["sent_ms"] or t > int(now.timestamp() * 1000)
                    for _, t in observed.values()
                )
            ):
                return await self._refresh(key, locked, False, stamp)
            if observed:
                await self.conn.executemany(
                    """INSERT INTO console_router_receipt
                    (tenant,path,dispatch,attempt,source_event,state,occurred_ms)
                    VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING""",
                    [(*key.key, ref, state, t) for ref, (state, t) in observed.items()],
                )
            return await self._refresh(key, locked, True, stamp)

    @staticmethod
    def _complete(stream, name, fingerprint, earliest, latest):
        if not stream:
            return False
        state = "queued"
        event_ids = set()
        for index, event in enumerate(stream):
            if not isinstance(event, dict):
                return False
            identity = event.get("event_id")
            if (
                not isinstance(identity, str)
                or not identity.strip()
                or len(identity) > 256
                or identity in event_ids
                or not identity.isprintable()
            ):
                return False
            event_ids.add(identity)
            if (
                type(event.get("sequence")) is not int
                or event["sequence"] != index
                or event.get("entity_id") != name
                or event.get("entity_type") != "handoff"
            ):
                return False
            try:
                stamp = datetime.fromisoformat(event.get("source_timestamp"))
                if stamp.utcoffset() is None:
                    return False
                observed_ms = int(stamp.timestamp() * 1000)
                if not earliest <= observed_ms <= latest:
                    return False
                earliest = observed_ms
            except (TypeError, ValueError, OverflowError, OSError):
                return False
            payload = event.get("payload")
            if not isinstance(payload, dict):
                return False
            if index == 0:
                if (
                    event.get("event_type") != "HandoffQueued"
                    or payload.get("fingerprint") != fingerprint
                    or payload.get("handoff_id") != name
                    or payload.get("state") != "queued"
                ):
                    return False
            else:
                target = payload.get("to")
                if (
                    event.get("event_type") != "HandoffStateChanged"
                    or payload.get("from") != state
                    or not isinstance(target, str)
                    or target not in _TRANSITIONS.get(state, ())
                ):
                    return False
                state = target
        return True

    async def _head(self, key):
        await self.conn.execute(
            "SELECT pg_advisory_xact_lock($1,hashtext($2))", 1273, key.path + ":" + key.dispatch
        )
        return await self.conn.fetchrow(
            """SELECT * FROM console_router_attempt
             WHERE tenant=$1 AND path=$2 AND dispatch=$3 ORDER BY attempt DESC LIMIT 1 FOR UPDATE""",
            *key.key[:3],
        )

    async def _current(self, key):
        row = await self._head(key)
        if not row or row["attempt"] != key.attempt:
            raise ValueError("attempt missing or superseded")
        if json.loads(row["binding"]) != asdict(key):
            raise PermissionError("attempt mismatch")
        return row

    async def _visibility(self, decision, until):
        if decision:
            await self.conn.execute(
                """UPDATE console_decision SET visible_until=COALESCE($3::timestamptz,'-infinity')
                      WHERE tenant_id=$1 AND decision_id=$2""",
                TENANT,
                decision,
                until,
            )

    async def send(
        self,
        key: Attempt,
        source_event: str,
        sent_ms: int,
        *,
        request_fingerprint=None,
        replay_only=False,
    ):
        """Commit before any delivery. Duplicate calls do not authorize another send."""
        if self.conn.is_in_transaction():
            raise RuntimeError("dispatch must commit independently")
        _ref(source_event)
        async with self._write():
            head = await self._head(key)
            _time(sent_ms, await self.conn.fetchval("SELECT clock_timestamp()"))
            if replay_only and (not head or head["attempt"] != key.attempt):
                return False
            if head:
                if (
                    head["attempt"] == key.attempt
                    and head["source_event"] == source_event
                    and head["sent_ms"] == sent_ms
                    and head["request_fingerprint"] == request_fingerprint
                    and json.loads(head["binding"]) == asdict(key)
                ):
                    return False
                if key.attempt == head["attempt"]:
                    await self.conn.execute(
                        "UPDATE console_router_attempt SET conflicted=true" + WHERE, *key.key
                    )
                elif key.attempt != head["attempt"] + 1 or sent_ms < head["sent_ms"]:
                    raise ValueError("invalid dispatch sequence")
                await self._visibility(head["decision_id"], None)
            elif key.attempt != 1:
                raise ValueError("missing first attempt")
            if not head or key.attempt != head["attempt"]:
                await self.conn.execute(
                    """INSERT INTO console_router_attempt
                    (tenant,path,dispatch,attempt,binding,source_event,sent_ms,request_fingerprint) VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                    *key.key,
                    json.dumps(asdict(key)),
                    source_event,
                    sent_ms,
                    request_fingerprint,
                )
                return True
        raise ValueError("conflicting dispatch replay")

    async def record(
        self, key: Attempt, source_event: str, raw_state: str, occurred_ms: int, *, actor: str
    ):
        if key.path == "muse":
            raise PermissionError("Muse requires registry evidence")
        if actor != key.recipient:
            raise PermissionError("unrelated worker")
        _ref(source_event)
        state = normalize(key.path, raw_state)
        if not state:
            return False
        async with self._write():
            row = await self._current(key)
            _time(occurred_ms, await self.conn.fetchval("SELECT clock_timestamp()"))
            dispatch_collision = source_event == row["source_event"]
            prev = await self.conn.fetchrow(
                "SELECT state,occurred_ms FROM console_router_receipt"
                + WHERE
                + " AND source_event=$5",
                *key.key,
                source_event,
            )
            if dispatch_collision:
                await self.conn.execute(
                    "UPDATE console_router_attempt SET conflicted=true" + WHERE, *key.key
                )
            elif prev:
                if (prev["state"], prev["occurred_ms"]) == (state, occurred_ms):
                    return False
                await self.conn.execute(
                    "UPDATE console_router_receipt SET conflicted=true"
                    + WHERE
                    + " AND source_event=$5",
                    *key.key,
                    source_event,
                )
            else:
                if occurred_ms < row["sent_ms"]:
                    raise ValueError("receipt does not follow dispatch")
                await self.conn.execute(
                    """INSERT INTO console_router_receipt
                  (tenant,path,dispatch,attempt,source_event,state,occurred_ms) VALUES($1,$2,$3,$4,$5,$6,$7)""",
                    *key.key,
                    source_event,
                    state,
                    occurred_ms,
                )
            await self._visibility(row["decision_id"], None)
        if dispatch_collision or prev:
            raise ValueError("conflicting evidence")
        return True

    async def _state(self, key):
        rows = await self.conn.fetch(
            """SELECT CASE WHEN conflicted THEN 'unknown' ELSE state END AS state,max(occurred_ms) AS ts FROM console_router_receipt"""
            + WHERE
            + " GROUP BY 1",
            *key.key,
        )
        return self._fold({r["state"]: r["ts"] for r in rows})

    @staticmethod
    def _fold(states):
        if "unknown" in states:
            return "unknown"
        ended = TERMINAL.intersection(states)
        if ended:
            return next(iter(ended)) if len(ended) == 1 else "unknown"
        if "blocked" in states and states["blocked"] >= states.get("running", -1):
            return "blocked"
        if "running" in states:
            return "running"
        return "accepted" if "accepted" in states else "sent"

    async def refresh(self, key: Attempt, *, allowed: bool, as_of_ms: int):
        """Called after a complete source read or an explicit revocation."""
        if key.path == "muse" and allowed is not False:
            raise PermissionError("Muse requires registry evidence")
        async with self._write():
            row = await self._current(key)
            return await self._refresh(key, row, allowed, as_of_ms)

    async def _refresh(self, key, row, allowed, as_of_ms):
        now = await self.conn.fetchval("SELECT clock_timestamp()")
        now_ms = int(now.timestamp() * 1000)
        _time(as_of_ms, now)
        prior = row["checked_ms"] or 0
        if allowed is True and (
            as_of_ms < prior
            or (
                row["checked_ms"] is not None and row["visible_until"] is None and as_of_ms == prior
            )
        ):
            raise ValueError("outdated source snapshot")
        fresh = allowed is True and as_of_ms >= row["sent_ms"] and as_of_ms + TTL_MS > now_ms
        until = now + timedelta(milliseconds=as_of_ms + TTL_MS - now_ms) if fresh else None
        state = await self._state(key) if fresh and not row["conflicted"] else "unknown"
        due = row["sent_ms"] + 1000 * key.threshold_seconds
        decision = row["decision_id"]
        pending = state == "sent" and as_of_ms >= due
        if pending and not decision:
            badge = hashlib.sha256(key.dispatch.encode()).hexdigest()[:12]
            draft = DecisionDraft(
                ItemKind.ESCALATION,
                f"Review {key.path} {badge} attempt {key.attempt} · unaccepted dispatch {key.dispatch[:72]}",
                "Decide whether the coordinator should follow up with the assigned worker.",
                key.project,
                key.milestone,
                context={**asdict(key), "sent_ms": row["sent_ms"], "deadline_ms": due},
                escalation_reason=EscalationReason.DISPATCH_UNACCEPTED,
            )
            item = DecisionInbox().submit(draft, at=now)
            decision, _ = await DecisionService._insert(
                self.conn,
                f"dispatch:{key.path}:{key.dispatch}:{key.attempt}",
                _snapshot(draft),
                item,
            )
        await self._visibility(decision, until if pending else None)
        await self.conn.execute(
            "UPDATE console_router_attempt SET checked_ms=$5,visible_until=$6,decision_id=$7"
            + WHERE,
            *key.key,
            max(prior, as_of_ms) if allowed is True else now_ms,
            until,
            decision,
        )
        return {"state": state}

    async def read(self, key: Attempt, *, allowed: bool):
        if allowed is not True:
            raise PermissionError("current source grant required")
        async with self.conn.transaction(isolation="read_committed"):
            row = await self._current(key)
            if not row["visible_until"] or row["visible_until"] <= await self.conn.fetchval(
                "SELECT clock_timestamp()"
            ):
                return {"state": "unknown"}
            return {
                **asdict(key),
                "sent_ms": row["sent_ms"],
                "state": "unknown" if row["conflicted"] else await self._state(key),
            }


async def snapshot(conn):
    # Select current attempts before applying visibility. Superseded rows
    # must not reappear if access to the replacement has expired.
    rows = await conn.fetch(
        """WITH bounded AS (
      SELECT a.* FROM console_router_attempt a
      WHERE a.tenant=$1 AND a.visible_until>statement_timestamp() AND NOT EXISTS (
        SELECT FROM console_router_attempt b WHERE b.tenant=a.tenant AND b.path=a.path
          AND b.dispatch=a.dispatch AND b.attempt>a.attempt)
      ORDER BY a.sent_ms DESC,a.path,a.dispatch LIMIT 101)
      SELECT a.binding,a.sent_ms,a.visible_until,a.conflicted,events.states FROM bounded a
      LEFT JOIN LATERAL (
        SELECT json_object_agg(state,ts) states FROM (
          SELECT CASE WHEN conflicted THEN 'unknown' ELSE state END AS state,max(occurred_ms) ts FROM console_router_receipt r
          WHERE r.tenant=a.tenant AND r.path=a.path AND r.dispatch=a.dispatch AND r.attempt=a.attempt
          GROUP BY 1
        ) latest
      ) events ON true ORDER BY a.sent_ms DESC,a.path,a.dispatch""",
        TENANT,
    )
    return {
        "truncated": len(rows) > 100,
        "items": [
            {
                **json.loads(row["binding"]),
                "sent_ms": row["sent_ms"],
                "expires_at": row["visible_until"].isoformat(),
                "state": "unknown"
                if row["conflicted"]
                else Router._fold(json.loads(row["states"] or "{}")),
            }
            for row in rows[:100]
        ],
    }
