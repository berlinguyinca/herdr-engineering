"""Private issue dispatch ledger. Only explicit worker evidence advances an attempt."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

import asyncpg

from .redact import redact_text

TERMINAL = frozenset({"done", "declined", "failed", "expired", "cancelled"})
RECEIPTS = TERMINAL | {"accepted", "running", "blocked"}


def _ref(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
        or redact_text(value) != value
    ):
        raise ValueError("invalid opaque reference")
    return value


def _repository(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"github\.com/[a-z0-9_-]{1,100}/[a-z0-9_.-]{1,100}", value)
        or value.split("/")[-1] in (".", "..")
        or redact_text(value) != value
    ):
        raise ValueError("expected canonical GitHub repository")
    return value


def _integer(value, minimum=1, maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid ledger number")
    return value


@dataclass(frozen=True)
class Access:
    """Server-resolved authority, refreshed by the caller for each operation."""

    tenant: str
    actor: str
    repositories: frozenset[str]
    may_dispatch: bool = False

    def __post_init__(self):
        _ref(self.tenant)
        _ref(self.actor)
        if type(self.may_dispatch) is not bool or not isinstance(self.repositories, frozenset):
            raise ValueError("invalid grant")
        for repository in self.repositories:
            _repository(repository)


class IssueLedger:
    def __init__(self, conn: asyncpg.Connection):
        self.conn = conn

    async def _attempt(self, access, dispatch, attempt):
        args = access.tenant, _ref(dispatch), _integer(attempt)
        # Serialize against all attempts for this issue, including reassignment.
        identity = await self.conn.fetchrow(
            """SELECT * FROM console_issue_dispatch
            WHERE tenant=$1 AND dispatch=$2 FOR UPDATE""",
            *args[:2],
        )
        if not identity or identity["repository"] not in access.repositories:
            raise PermissionError("unknown dispatch")
        row = await self.conn.fetchrow(
            """SELECT a.*, EXISTS(SELECT FROM console_issue_attempt
            WHERE tenant=$1 AND dispatch=$2 AND attempt>$3) AS superseded
            FROM console_issue_attempt a WHERE tenant=$1 AND dispatch=$2 AND attempt=$3""",
            *args,
        )
        if not row or access.actor not in (row["sender"], row["recipient"]):
            raise PermissionError("unknown dispatch")
        return {**identity, **row}

    async def _events(self, row):
        events = await self.conn.fetch(
            """SELECT source_event,state,occurred_ms,observed_ms FROM console_issue_receipt
            WHERE tenant=$1 AND dispatch=$2 AND attempt=$3 ORDER BY occurred_ms,source_event""",
            row["tenant"],
            row["dispatch"],
            row["attempt"],
        )
        shared = {
            key: row[key]
            for key in ("tenant", "dispatch", "attempt", "sender", "recipient", "threshold_seconds")
        }
        return [
            {**shared, "version": 1, "task_ref": row["dispatch"], "path": "github", **e}
            for e in events
        ]

    async def _view(self, row):
        events = await self._events(row)
        priority = {"sent": 0, "accepted": 1, "blocked": 2, "running": 3}
        current = max(
            events,
            key=lambda e: (
                e["state"] in TERMINAL,
                e["state"] in ("running", "blocked"),
                e["occurred_ms"],
                priority.get(e["state"], 4),
            ),
        )
        return {
            **row,
            "state": current["state"],
            "accepted_ms": next(
                (e["occurred_ms"] for e in events if e["state"] == "accepted"), None
            ),
            "deadline_ms": row["sent_ms"] + 1000 * row["threshold_seconds"],
        }

    async def read(self, access: Access, dispatch: str, attempt: int):
        async with self.conn.transaction(isolation="read_committed"):
            return await self._view(await self._attempt(access, dispatch, attempt))

    async def events(self, access: Access, dispatch: str, attempt: int):
        async with self.conn.transaction(isolation="read_committed"):
            return await self._events(await self._attempt(access, dispatch, attempt))

    async def _append(self, row, event, state, at):
        _ref(event)
        now = await self.conn.fetchval(
            "SELECT floor(extract(epoch FROM clock_timestamp())*1000)::bigint"
        )
        _integer(at, row["sent_ms"], now)
        events = await self._events(row)
        for prior in events:
            if prior["source_event"] == event:
                if (prior["state"], prior["occurred_ms"]) != (state, at):
                    raise ValueError("conflicting replay")
                return await self._view(row)
        if row["superseded"] or (state == "sent" and events):
            raise ValueError("dispatch has been replaced")
        for prior in events:
            if prior["state"] in TERMINAL and (state in TERMINAL or at > prior["occurred_ms"]):
                raise ValueError("closed attempt")
            if state in TERMINAL and at < prior["occurred_ms"]:
                raise ValueError("terminal evidence predates later work")
        await self.conn.execute(
            """INSERT INTO console_issue_receipt(tenant,dispatch,attempt,source_event,state,occurred_ms)
            VALUES($1,$2,$3,$4,$5,$6)""",
            row["tenant"],
            row["dispatch"],
            row["attempt"],
            event,
            state,
            at,
        )
        return await self._view(row)

    async def send(
        self,
        access: Access,
        *,
        repository: str,
        number: int,
        attempt: int,
        recipient: str,
        event: str,
        at: int,
        threshold: int,
    ):
        if not access.may_dispatch or _repository(repository) not in access.repositories:
            raise PermissionError("dispatch not authorized")
        _integer(number)
        _integer(attempt)
        _integer(at, 0, 2**63 - 1)
        _ref(recipient)
        _integer(threshold, 1, 86400)
        if recipient == access.actor:
            raise ValueError("worker must differ from dispatcher")
        async with self.conn.transaction(isolation="read_committed"):
            await self.conn.execute(
                """INSERT INTO console_issue_dispatch(tenant,dispatch,repository,issue_number)
                VALUES($1,$2,$3,$4) ON CONFLICT(tenant,repository,issue_number) DO NOTHING""",
                access.tenant,
                uuid.uuid4().hex,
                repository,
                number,
            )
            key = await self.conn.fetchval(
                """SELECT dispatch FROM console_issue_dispatch
                WHERE tenant=$1 AND repository=$2 AND issue_number=$3 FOR UPDATE""",
                access.tenant,
                repository,
                number,
            )
            latest = await self.conn.fetchrow(
                """SELECT attempt,sent_ms FROM console_issue_attempt
                WHERE tenant=$1 AND dispatch=$2 ORDER BY attempt DESC LIMIT 1""",
                access.tenant,
                key,
            )
            next_number = latest["attempt"] + 1 if latest else 1
            if attempt > next_number or (
                attempt == next_number and latest and at < latest["sent_ms"]
            ):
                raise ValueError("invalid attempt sequence")
            if attempt == next_number:
                if latest and await self.conn.fetchval(
                    """SELECT EXISTS(
                    SELECT FROM console_issue_receipt WHERE tenant=$1 AND dispatch=$2
                    AND (occurred_ms>$3 OR (source_event=$4 AND state='sent')))""",
                    access.tenant,
                    key,
                    at,
                    _ref(event),
                ):
                    raise ValueError("stale or repeated send evidence")
                await self.conn.execute(
                    """INSERT INTO console_issue_attempt(tenant,dispatch,attempt,sender,recipient,sent_ms,threshold_seconds)
                    VALUES($1,$2,$3,$4,$5,$6,$7)""",
                    access.tenant,
                    key,
                    attempt,
                    access.actor,
                    recipient,
                    at,
                    threshold,
                )
            row = await self._attempt(access, key, attempt)
            if (row["sender"], row["recipient"], row["threshold_seconds"], row["sent_ms"]) != (
                access.actor,
                recipient,
                threshold,
                at,
            ):
                raise ValueError("attempt identity is immutable")
            return await self._append(row, event, "sent", at)

    async def receipt(
        self, access: Access, *, dispatch: str, attempt: int, state: str, event: str, at: int
    ):
        if not isinstance(state, str) or state not in RECEIPTS:
            raise ValueError("explicit worker receipt required")
        async with self.conn.transaction(isolation="read_committed"):
            row = await self._attempt(access, dispatch, attempt)
            if access.actor != row["recipient"]:
                raise PermissionError("worker identity mismatch")
            return await self._append(row, event, state, at)
