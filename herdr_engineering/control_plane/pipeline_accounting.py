"""Pipeline session ledger: identity, lifecycle receipts and outcomes.

Records what already happened. Nothing here launches, cancels, merges or reverts anything.
"""

from __future__ import annotations

import re
from dataclasses import astuple, dataclass, fields, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import asyncpg

from .project_planning import TENANT
from .redact import redact_text

ZONE = "America/Los_Angeles"
MAX_TOKENS = 10**12

_REF = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"
_NAME = r"[a-z][a-z0-9_-]{0,63}"
_BRANCH = r"(?!.*(?:\.\.|//|/\.|\.lock(?:/|\Z)))[A-Za-z0-9][A-Za-z0-9._/-]{0,198}[A-Za-z0-9_-]|[A-Za-z0-9]"
_FORMATS = {
    "session_id": _REF,
    "run_id": _REF,
    "agent_id": _REF,
    "role": _NAME,
    "pool": _NAME,
    "cluster": r"[a-z0-9][a-z0-9_-]{0,31}",
    "host": r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}",
    "job_id": r"[0-9]{1,18}(?:_[0-9]{1,9})?",
    "room_ref": _REF,
    "herdr_session": _REF,
    "worktree_ref": _REF,
    "branch": _BRANCH,
    "repository": r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}",
    "task_ref": _REF,
    "task_type": _NAME,
    "reservation": r"[A-Za-z0-9_-]{1,128}",  # the operation of cluster_reservations.reserve
    "event_id": _REF,
    "provider": _NAME,
    "artifact_ref": _REF,
    "cause": _NAME,
}
# An IPv4 literal (also with a trailing dot, but not a longer version number), or a short or full IPv6 one.
_ADDRESS = re.compile(
    r"(?<![0-9])(?<![0-9]\.)[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?!\.?[0-9])"
    r"|::|(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f])"
)
_OPTIONAL = {"cluster", "job_id", "room_ref", "herdr_session", "worktree_ref", "branch", "task_ref", "reservation"}


class Conflict(Exception):
    """The receipt contradicts what is already recorded."""


class Kind(StrEnum):
    SPAWN = "spawn"
    CLAIM = "claim"
    HEARTBEAT_LOST = "heartbeat_lost"
    PROOF_POSTED = "proof_posted"
    VERDICT = "verdict"
    MERGE = "merge"
    REVERT = "revert"
    RESPAWN = "respawn"
    REAP = "reap"
    USAGE = "usage"
    END = "end"


# Outcomes of the work can arrive after the worker is gone; its own activity cannot.
_OUTCOMES = (Kind.VERDICT, Kind.MERGE, Kind.REVERT)
_TERMINAL = (Kind.END, Kind.REAP)
_PAYLOAD: dict[Kind, set[str]] = {
    Kind.USAGE: {"provider", "tokens"},
    Kind.PROOF_POSTED: {"artifact_ref"},
    Kind.VERDICT: {"verdict"},
    Kind.REAP: {"cause"},
    Kind.END: {"state"},
}


@dataclass(frozen=True)
class Session:
    """``cluster`` and ``job_id`` are both None for a session outside Slurm.

    ``reservation`` names the capacity hold the session ran under, released or not.
    """

    session_id: str
    run_id: str
    agent_id: str
    role: str
    pool: str
    cluster: str | None
    host: str
    job_id: str | None
    room_ref: str | None
    herdr_session: str | None
    worktree_ref: str | None
    branch: str | None
    repository: str
    issue: int | None
    task_ref: str | None
    task_type: str
    started_at: datetime
    reservation: str | None = None


@dataclass(frozen=True)
class Event:
    event_id: str
    kind: Kind
    at: datetime
    provider: str | None = None
    tokens: int | None = None
    artifact_ref: str | None = None
    verdict: str | None = None
    state: str | None = None
    cause: str | None = None


_SESSION_COLUMNS = tuple(f.name for f in fields(Session))
_EVENT_COLUMNS = tuple(f.name for f in fields(Event))
_PAYLOAD_COLUMNS = _EVENT_COLUMNS[3:]


def _text(name: str, value: Any) -> None:
    if (
        not isinstance(value, str)
        or not re.fullmatch(_FORMATS[name], value)
        or _ADDRESS.search(value)
        or redact_text(value) != value
    ):
        raise ValueError(f"invalid {name}")


def _time(value: Any) -> None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("a time with a UTC offset is required")


def _check_session(session: Session) -> None:
    for name in _SESSION_COLUMNS:
        value = getattr(session, name)
        if name in _FORMATS and not (value is None and name in _OPTIONAL):
            _text(name, value)
    if session.issue is not None and (
        type(session.issue) is not int or not 0 < session.issue < 2**63
    ):
        raise ValueError("invalid issue")
    if (session.cluster is None) != (session.job_id is None):
        raise ValueError("cluster and job_id belong together")
    if session.reservation is not None and session.cluster is None:
        raise ValueError("a reservation needs a cluster")
    _time(session.started_at)


def _check_event(event: Event) -> None:
    _text("event_id", event.event_id)
    _time(event.at)
    if not isinstance(event.kind, Kind) or event.kind is Kind.SPAWN:
        raise ValueError("invalid event kind")
    required = set(_PAYLOAD.get(event.kind, ()))
    if event.kind is Kind.END and event.state == "failed":
        required.add("cause")
    if {name for name in _PAYLOAD_COLUMNS if getattr(event, name) is not None} != required:
        raise ValueError("invalid event payload")
    for name in required & set(_FORMATS):
        _text(name, getattr(event, name))
    if "tokens" in required and (
        type(event.tokens) is not int or not 0 <= event.tokens <= MAX_TOKENS
    ):
        raise ValueError("invalid tokens")
    if "verdict" in required and event.verdict not in ("PASS", "FAIL"):
        raise ValueError("invalid verdict")
    if "state" in required and event.state not in ("completed", "failed", "cancelled"):
        raise ValueError("invalid state")


def _independent(conn: asyncpg.Connection) -> None:
    if conn.is_in_transaction():
        raise RuntimeError("independent transaction required")


async def _insert_event(conn: asyncpg.Connection, session_id: str, event: Event) -> None:
    marks = ",".join(f"${n}" for n in range(1, len(_EVENT_COLUMNS) + 3))
    await conn.execute(
        f"INSERT INTO pipeline_session_events(tenant,session_id,{','.join(_EVENT_COLUMNS)}) VALUES({marks})",
        TENANT,
        session_id,
        *astuple(event),
    )


async def start(conn: asyncpg.Connection, session: Session) -> bool:
    """Record a session and its spawn. True once; an identical replay is False, a different one is a Conflict."""
    _check_session(session)
    # PostgreSQL answers in UTC, and Python never equates a local time in a repeated hour with its UTC instant.
    session = replace(session, started_at=session.started_at.astimezone(UTC))
    _independent(conn)
    marks = ",".join(f"${n}" for n in range(1, len(_SESSION_COLUMNS) + 2))
    async with conn.transaction(isolation="read_committed"):
        # The reservation is checked only for a new session, so a contradicting replay is always a Conflict.
        try:
            created = await conn.fetchval(
                f"""INSERT INTO pipeline_sessions(tenant,{",".join(_SESSION_COLUMNS)}) VALUES({marks})
                    ON CONFLICT DO NOTHING RETURNING true""",
                TENANT,
                *astuple(session),
            )
        except asyncpg.ForeignKeyViolationError:
            raise ValueError("unknown reservation for this cluster") from None
        if created:
            # Raising undoes the insert. Holds are never deleted and keep their cluster, so no lock is needed.
            if session.reservation is not None and session.cluster != await conn.fetchval(
                "SELECT cluster FROM console_cluster_hold WHERE tenant=$1 AND operation=$2",
                TENANT,
                session.reservation,
            ):
                raise ValueError("unknown reservation for this cluster")
            await _insert_event(
                conn, session.session_id, Event("spawn", Kind.SPAWN, session.started_at)
            )
            return True
        row = await conn.fetchrow(
            f"SELECT {','.join(_SESSION_COLUMNS)} FROM pipeline_sessions WHERE tenant=$1 AND session_id=$2",
            TENANT,
            session.session_id,
        )
        if tuple(row) != astuple(session):
            raise Conflict("session is already recorded with other details")
        return False


async def record(conn: asyncpg.Connection, session_id: str, event: Event) -> bool:
    """Record one receipt. True once; an identical replay is False, a contradiction is a Conflict."""
    _text("session_id", session_id)
    _check_event(event)
    event = replace(event, at=event.at.astimezone(UTC))
    _independent(conn)
    async with conn.transaction(isolation="read_committed"):
        # The row lock serializes every writer of this session.
        session = await conn.fetchrow(
            """SELECT started_at,ended_at FROM pipeline_sessions
               WHERE tenant=$1 AND session_id=$2 FOR UPDATE""",
            TENANT,
            session_id,
        )
        if session is None:
            raise ValueError("unknown session")
        known = await conn.fetchrow(
            f"""SELECT {",".join(_EVENT_COLUMNS)} FROM pipeline_session_events
                WHERE tenant=$1 AND session_id=$2 AND event_id=$3""",
            TENANT,
            session_id,
            event.event_id,
        )
        if known is not None:
            if tuple(known) != astuple(event):
                raise Conflict("receipt is already recorded with other details")
            return False
        await _check_order(conn, session_id, session, event)
        await _insert_event(conn, session_id, event)
        if event.kind in _TERMINAL:
            await conn.execute(
                "UPDATE pipeline_sessions SET ended_at=$3,end_state=$4 WHERE tenant=$1 AND session_id=$2",
                TENANT,
                session_id,
                event.at,
                event.state or "reaped",
            )
        return True


async def _check_order(conn, session_id: str, session: asyncpg.Record, event: Event) -> None:
    if event.at < session["started_at"]:
        raise ValueError("event precedes its session")
    ended = session["ended_at"]
    if event.kind in _TERMINAL:
        if ended is not None:
            raise Conflict("session already ended")
        last = await conn.fetchval(
            """SELECT max(at) FROM pipeline_session_events
               WHERE tenant=$1 AND session_id=$2 AND NOT kind=ANY($3::text[])""",
            TENANT,
            session_id,
            list(_OUTCOMES),
        )
        if last > event.at:
            raise Conflict("session was active after this end")
    elif event.kind not in _OUTCOMES:
        # A receipt delivered late is accepted when it happened before the end.
        if ended is not None and event.at > ended:
            raise Conflict("session already ended")
    elif event.kind is not Kind.VERDICT:
        seen = {
            row["kind"]: row["at"]
            for row in await conn.fetch(
                """SELECT kind,at FROM pipeline_session_events
                   WHERE tenant=$1 AND session_id=$2 AND kind IN ('merge','revert')""",
                TENANT,
                session_id,
            )
        }
        if event.kind in seen:
            raise Conflict(f"{event.kind} is already recorded")
        if event.kind is Kind.REVERT and ("merge" not in seen or event.at < seen["merge"]):
            raise ValueError("a revert follows its merge")


_VIEW = f"{','.join(_SESSION_COLUMNS)},ended_at,end_state"


async def for_issue(conn: asyncpg.Connection, repository: str, issue: int) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        f"""SELECT {_VIEW} FROM pipeline_sessions
            WHERE tenant=$1 AND repository=$2 AND issue=$3 ORDER BY started_at,session_id""",
        TENANT,
        repository,
        issue,
    )
    return [dict(row) for row in rows]


async def history(conn: asyncpg.Connection, session_id: str) -> dict[str, Any] | None:
    """One session with its receipts in the order they happened, or None when it is unknown."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        session = await conn.fetchrow(
            f"SELECT {_VIEW} FROM pipeline_sessions WHERE tenant=$1 AND session_id=$2",
            TENANT,
            session_id,
        )
        if session is None:
            return None
        events = await conn.fetch(
            f"""SELECT {",".join(_EVENT_COLUMNS)} FROM pipeline_session_events
                WHERE tenant=$1 AND session_id=$2 ORDER BY at,seq""",
            TENANT,
            session_id,
        )
    return {"session": dict(session), "events": [dict(row) for row in events]}


async def report(conn: asyncpg.Connection, now: datetime | None = None) -> dict[str, Any]:
    """Aggregates as of ``now``. A rate without observations is None, never zero.

    ``reverts``: merges of the last 7 days and how many of those were reverted.
    ``judges``: verdicts of the last 28 days. ``failures``: reaps and failed ends of the last 12 weeks,
    by the Pacific Monday starting the week. ``claude_nights``: the last 7 nights, each running from
    Pacific noon to noon and named after the day it began, so the 01:00 window belongs to the evening before.
    """
    now = now or datetime.now(UTC)
    _time(now)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        live = await conn.fetchval(
            """SELECT count(*) FROM pipeline_sessions
               WHERE tenant=$1 AND started_at<=$2 AND (ended_at IS NULL OR ended_at>$2)""",
            TENANT,
            now,
        )
        outcome = await conn.fetchrow(
            """SELECT count(*) AS merges,count(r.at) AS reverted FROM pipeline_session_events m
               LEFT JOIN pipeline_session_events r ON r.tenant=m.tenant AND r.session_id=m.session_id
                 AND r.kind='revert' AND r.at<=$2
               WHERE m.tenant=$1 AND m.kind='merge' AND m.at<=$2 AND m.at>$2-interval '7 days'""",
            TENANT,
            now,
        )
        judges = await conn.fetch(
            """SELECT s.task_type,count(*) AS total,count(*) FILTER (WHERE e.verdict='FAIL') AS failed
               FROM pipeline_session_events e JOIN pipeline_sessions s USING(tenant,session_id)
               WHERE e.tenant=$1 AND e.kind='verdict' AND e.at<=$2 AND e.at>$2-interval '28 days'
               GROUP BY s.task_type ORDER BY s.task_type""",
            TENANT,
            now,
        )
        failures = await conn.fetch(
            """SELECT date_trunc('week',at AT TIME ZONE $3)::date AS week,cause,count(*) AS count
               FROM pipeline_session_events
               WHERE tenant=$1 AND kind IN ('reap','end') AND cause IS NOT NULL
                 AND at<=$2 AND at>$2-interval '84 days'
               GROUP BY 1,2 ORDER BY 1 DESC,3 DESC,2""",
            TENANT,
            now,
            ZONE,
        )
        nights = await conn.fetch(
            """SELECT (at AT TIME ZONE $3-interval '12 hours')::date AS night,sum(tokens)::bigint AS tokens
               FROM pipeline_session_events
               WHERE tenant=$1 AND kind='usage' AND provider='claude' AND at<=$2 AND at>$2-interval '9 days'
                 AND (at AT TIME ZONE $3-interval '12 hours')::date
                     >($2::timestamptz AT TIME ZONE $3-interval '12 hours')::date-7
               GROUP BY 1 ORDER BY 1""",
            TENANT,
            now,
            ZONE,
        )
    return {
        "as_of": now,
        "live": live,
        "reverts": {**outcome, "rate": _rate(outcome["reverted"], outcome["merges"])},
        "judges": [{**row, "rate": _rate(row["failed"], row["total"])} for row in judges],
        "failures": [{**row, "week": row["week"].isoformat()} for row in failures],
        "claude_nights": [{**row, "night": row["night"].isoformat()} for row in nights],
    }


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def route(handler, server):
    """Operator-only aggregates. There is no write route: receipts come from trusted local callers."""
    if (
        not server._keys
        or len(handler.headers.get_all("X-API-Key") or []) != 1
        or handler._role() != "operator"
    ):
        return handler._deny(403, "authenticated operator access required")
    if "?" in handler.path:
        return handler._deny(400, "unsupported accounting request")
    source = server.repo._durable_history
    if not callable(getattr(source, "_get_pool", None)):
        return handler._deny(503, "accounting storage unavailable")

    async def execute():
        pool = await source._get_pool()
        async with pool.acquire(timeout=5) as conn:
            return await report(conn)

    try:
        result = source.run(execute())
    except Exception:
        return handler._json({"error": "accounting storage unavailable"}, 503)
    return handler._json({**result, "as_of": result["as_of"].isoformat()})
