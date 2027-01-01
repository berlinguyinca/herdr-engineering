"""Durable admission for explicitly configured remediation. This module runs no commands."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from uuid import UUID, uuid4

import asyncpg

from . import policy_classes as pc
from .class_lifecycle import load_class
from .console_storage import console_query, supports_console
from .decision_inbox import (
    DecisionDraft,
    DecisionInbox,
    EscalationReason,
    ItemKind,
    default_schedule,
)
from .decision_routes import DecisionService, _snapshot
from .launch_stop import STOP_READER, coverage, recent_checks, record_check
from .project_planning import TENANT
from .redact import redact_text

log = logging.getLogger(__name__)

# Settlement codes of attempts that lost their approval or their caller. They
# consume the reservation but say nothing about the health of the target. An
# expired or unverified attempt is not one of them: repeating it pauses the target.
INTERRUPTED = frozenset({"revoked", "cancelled"})


class Action(StrEnum):
    RESTART_SESSION = "restart_session"
    REAUTHENTICATE = "reauthenticate"
    REQUEUE_JOB = "requeue_job"


def identifier(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9:._-]{0,63}", value)
        or redact_text(value) != value
    ):
        raise ValueError("invalid watcher identifier")
    return value


@dataclass(frozen=True)
class Envelope:
    target: str
    agent: str
    project: str
    action: Action
    policy: pc.PolicyClass
    estimated_cost: float
    limit: int
    window_seconds: int

    def __post_init__(self):
        for value in (self.target, self.agent, self.project):
            identifier(value)
        if not isinstance(self.action, Action) or not isinstance(self.policy, pc.PolicyClass):
            raise ValueError("explicit action and policy required")
        if type(self.limit) is not int or not 1 <= self.limit <= 100:
            raise ValueError("invalid attempt limit")
        if type(self.window_seconds) is not int or not 60 <= self.window_seconds <= 604800:
            raise ValueError("invalid rolling window")
        if self.estimated_cost is None:
            raise ValueError("missing cost")
        self.request(0)

    def fingerprint(self) -> bytes:
        payload = json.dumps(asdict(self), sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).digest()

    def request(self, at: float) -> pc.ActionRequest:
        return pc.ActionRequest(
            actor=self.agent,
            action_type=self.action.value,
            target=pc.Target("service", self.target),
            project=self.project,
            at=at,
            estimated_cost=self.estimated_cost,
            currency=self.policy.ceiling.currency,
        )


@dataclass(frozen=True)
class Admission:
    reason: str
    attempt_id: UUID | None = None
    escalated: bool = False

    @property
    def admitted(self) -> bool:
        return self.attempt_id is not None


class WatcherGate:
    """One transaction serializes admission, cap consumption, results and STOP.

    Callers own the database connection. All instances share PostgreSQL state.
    The caller must recheck current() before side effects and during execution.
    """

    def __init__(self, conn: asyncpg.Connection, *, notify=None):
        self.conn = conn
        self.notify = notify

    def _changed(self):
        self._hint("watcher_status", "targets", "WatcherStatusChanged")

    def _hint(self, entity_type: str, entity_id: str, event_type: str) -> None:
        if self.notify is not None:
            try:
                self.notify(
                    {
                        "entity_type": entity_type,
                        "entity_id": entity_id,
                        "event_type": event_type,
                        "sequence": 0,
                        "payload": {},
                    }
                )
            except Exception:
                # The transaction already committed. A missing hint requires a snapshot.
                pass

    async def state(self, *, lock=False):
        query = "SELECT stopped,generation FROM watcher_control WHERE singleton"
        row = await self.conn.fetchrow(query + " FOR UPDATE" if lock else query)
        if not row:
            raise RuntimeError("watcher control unavailable")
        return dict(row)

    async def set_stop(self, stopped: bool, *, actor: str, expected_generation: int | None = None):
        identifier(actor)
        if type(stopped) is not bool:
            raise ValueError("explicit stop state required")
        if self.conn.is_in_transaction():
            raise RuntimeError("watcher mutations must commit before returning")
        async with self.conn.transaction(isolation="read_committed"):
            state = await self.state(lock=True)
            if not stopped and (
                type(expected_generation) is not int or state["generation"] != expected_generation
            ):
                raise ValueError("stale watcher control generation")
            if not stopped and not state["stopped"]:
                return state
            generation = await self.conn.fetchval(
                """UPDATE watcher_control SET stopped=$1,generation=generation+1
                                                   WHERE singleton RETURNING generation""",
                stopped,
            )
            await self.conn.execute(
                "INSERT INTO watcher_stop_audit(generation,stopped,actor) VALUES($1,$2,$3)",
                generation,
                stopped,
                actor,
            )
            announced, created = await self._try_announce_stop() if stopped else (True, False)
        if created:
            self._hint("decision_inbox", "pending", "DecisionInboxChanged")
        result = {"generation": generation, "stopped": stopped}
        return result if announced else {**result, "announced": False}

    async def _try_announce_stop(self) -> tuple[bool, bool]:
        """(the engagement has its inbox item, this call made it). STOP wins over its notice."""
        try:
            async with self.conn.transaction():  # a savepoint: a failure leaves STOP engaged
                await self.conn.execute("SET LOCAL lock_timeout='2s'")
                return True, await self._announce_stop()
        except Exception as exc:
            # A lost connection also lands here; the outer COMMIT then fails and nothing is reported.
            log.warning("Emergency STOP inbox item could not be made (%s)", type(exc).__name__)
            return False, False

    async def _announce_stop(self) -> bool:
        """Make this engagement's one urgent inbox item, unless it already has it."""
        # The engagement began at the first STOP after the last release; repeats only add rows.
        generation = await self.conn.fetchval(
            """SELECT min(generation) FROM watcher_stop_audit WHERE stopped AND generation >
            coalesce((SELECT max(generation) FROM watcher_stop_audit WHERE NOT stopped),0)"""
        )
        source = f"emergency_stop:{generation}"
        if await self.conn.fetchval(
            "SELECT 1 FROM console_decision WHERE tenant_id=$1 AND source_ref=$2", TENANT, source
        ):
            return False
        draft = DecisionDraft(
            ItemKind.ESCALATION,
            "Emergency STOP engaged",
            "Watcher actions, scheduler execution claims and CI fix dispatch are refused "
            "until the owner releases STOP.",
            "fleet",
            "emergency-stop",
            context={"generation": generation},
            escalation_reason=EscalationReason.EMERGENCY_STOP,
            urgent=True,
        )
        # Store eligibility; the operator's urgency override is applied on every read.
        item = DecisionInbox(replace(default_schedule(), urgency_override_enabled=True)).submit(
            draft, at=await self.conn.fetchval("SELECT clock_timestamp()")
        )
        _, created = await DecisionService._insert(self.conn, source, _snapshot(draft), item)
        return created

    async def resume(self, decision_id: str, *, owner: str, generation: int) -> None:
        """Release one reviewed pause without resetting the run or spend ledgers."""
        identifier(owner)
        if self.conn.is_in_transaction():
            raise RuntimeError("watcher mutations must commit before returning")
        async with self.conn.transaction(isolation="read_committed"):
            state = await self.state(lock=True)
            if state["stopped"] or type(generation) is not int or state["generation"] != generation:
                raise ValueError("STOP state changed")
            released = await self.conn.fetchval(
                """UPDATE watcher_escalation e SET resolved_at=clock_timestamp(),
                    resolved_by=$1,resolved_generation=$2,
                    released_settlement=nextval('watcher_settlement_seq')
                FROM console_decision d JOIN console_resolution r USING(tenant_id,decision_id)
                WHERE d.tenant_id=$3 AND d.decision_id=$4
                  AND d.source_ref='watcher:'||e.escalation_id::text
                  AND r.resolution='approve' AND e.resolved_at IS NULL
                  AND NOT EXISTS (SELECT FROM watcher_attempt a
                                  WHERE a.target=e.target AND a.finished_at IS NULL)
                RETURNING true""",
                owner,
                generation,
                TENANT,
                decision_id,
            )
            if not released:
                raise ValueError("unapproved, stale or unsettled pause")
        self._changed()

    async def current(self, attempt_id: UUID, rule: Envelope) -> bool:
        """Check the latest trusted envelope, including changes to cap, spend and authorization."""
        if self.conn.is_in_transaction() or not isinstance(rule, Envelope):
            return False
        async with self.conn.transaction(isolation="read_committed"):
            if await load_class(self.conn, rule.policy.name) != rule.policy:
                return False
            at = await self.conn.fetchval(
                """SELECT clock_timestamp() FROM watcher_attempt a JOIN watcher_control c
                ON c.singleton AND a.generation=c.generation WHERE NOT c.stopped AND a.attempt_id=$1
                AND a.envelope_digest=$2 AND a.finished_at IS NULL
                AND NOT EXISTS(SELECT FROM watcher_escalation e WHERE e.target=a.target AND e.resolved_at IS NULL)
                AND clock_timestamp() >= a.admitted_at AND clock_timestamp()<a.expires_at""",
                attempt_id,
                rule.fingerprint(),
            )
            return bool(at and pc.match(rule.policy, rule.request(at.timestamp())).matched)

    async def expired(self, attempt_id: UUID) -> bool:
        """Whether an attempt used up its whole rolling window without a STOP since admission.

        This does not read the approval class or the envelope again. A change to them
        within the caller's last poll before the window ends still counts as expired.
        ``expires_at`` can be earlier, when the approval's own schedule closes.
        """
        return bool(
            await self.conn.fetchval(
                """SELECT clock_timestamp()>=a.admitted_at+a.window_seconds*interval '1 second'
                FROM watcher_attempt a JOIN watcher_control c
                ON c.singleton AND a.generation=c.generation
                WHERE NOT c.stopped AND a.attempt_id=$1""",
                attempt_id,
            )
        )

    async def reserve(self, rule: Envelope, operation_id: str) -> Admission:
        result = await self._reserve(rule, operation_id)
        if result.admitted or result.escalated:
            self._changed()
        return result

    async def _reserve(self, rule: Envelope, operation_id: str) -> Admission:
        identifier(operation_id)
        if not isinstance(rule, Envelope):
            return Admission("no_envelope")
        if self.conn.is_in_transaction():
            raise RuntimeError("watcher mutations must commit before returning")
        async with self.conn.transaction(isolation="read_committed"):
            state = await self.state(lock=True)
            if state["stopped"]:
                return Admission("emergency_stop")
            if await self.conn.fetchval(
                "SELECT 1 FROM watcher_attempt WHERE operation_id=$1", operation_id
            ):
                return Admission("duplicate")
            pending = await self.conn.fetchval(
                """SELECT reason FROM watcher_escalation
                  WHERE target=$1 AND resolved_at IS NULL""",
                rule.target,
            )
            if pending:
                return Admission(pending)
            policy = await load_class(self.conn, rule.policy.name)
            if policy != rule.policy:
                return Admission("outside_policy")
            now = await self.conn.fetchval("SELECT clock_timestamp()")
            request = rule.request(now.timestamp())
            since = max(policy.created_at, policy.window.started_at or 0)
            boundary = policy.retained_boundary
            totals = await self.conn.fetchrow(
                """SELECT coalesce(sum(cost),0) AS total,
                coalesce(sum(cost) FILTER(WHERE admitted_at<$3),0) AS retained,
                bool_or(currency<>$4 OR admitted_at>$5) AS conflict FROM watcher_attempt
                WHERE policy_name=$1 AND admitted_at>=$2""",
                policy.name,
                datetime.fromtimestamp(since, UTC),
                datetime.fromtimestamp(boundary, UTC) if boundary is not None else None,
                request.currency,
                now,
            )
            if totals["conflict"]:
                return Admission("unverified_spend")

            def spend(name, *, at, since):
                return Fraction(totals["total"] if at == request.at else totals["retained"])

            decision = pc.evaluate([policy], request, at=request.at, spend=spend)
            if not decision.may_run_without_a_card:
                return Admission("outside_policy")
            cutoff = now - timedelta(seconds=rule.window_seconds)
            counts = await self.conn.fetchrow(
                """SELECT count(*) FILTER(WHERE target=$1) AS target_runs,
                count(*) FILTER(WHERE agent=$2) AS agent_runs FROM watcher_attempt
                WHERE (target=$1 OR agent=$2) AND admitted_at>$3""",
                rule.target,
                rule.agent,
                cutoff,
            )
            if max(counts.values()) >= rule.limit:
                await self._escalate(rule.target, rule.agent, rule.project, "cap_exhausted", None)
                return Admission("cap_exhausted", escalated=True)
            attempt = uuid4()
            expires = min(
                now + timedelta(seconds=rule.window_seconds),
                datetime.fromtimestamp(policy.window.closed(request.at), UTC),
            )
            await self.conn.execute(
                """INSERT INTO watcher_attempt(attempt_id,operation_id,generation,target,agent,
                project,action,policy_name,currency,cost,admitted_at,expires_at,audit,envelope_digest,attempt_limit,window_seconds)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)""",
                attempt,
                operation_id,
                state["generation"],
                rule.target,
                rule.agent,
                rule.project,
                rule.action.value,
                policy.name,
                request.currency,
                Decimal(str(rule.estimated_cost)),
                now,
                expires,
                json.dumps(pc.audit_record(decision, request)),
                rule.fingerprint(),
                rule.limit,
                rule.window_seconds,
            )
            return Admission("admitted", attempt)

    async def _escalate(self, target, agent, project, reason, failure):
        escalation = await self.conn.fetchval(
            """INSERT INTO watcher_escalation(escalation_id,target,agent,project,reason,failure_code)
            VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING RETURNING escalation_id""",
            uuid4(),
            target,
            agent,
            project,
            reason,
            failure,
        )

        if escalation:
            draft = DecisionDraft(
                ItemKind.ESCALATION,
                "Review paused remediation for " + target,
                "The watcher will stay paused pending investigation.",
                project,
                "remediation",
                context={
                    "escalation": str(escalation),
                    "reason": reason,
                    "agent": agent,
                    "target": target,
                },
                escalation_reason=EscalationReason.SELF_HEALING_CAP_EXHAUSTED,
            )
            item = DecisionInbox().submit(
                draft, at=await self.conn.fetchval("SELECT clock_timestamp()")
            )
            await DecisionService._insert(
                self.conn, "watcher:" + str(escalation), _snapshot(draft), item
            )

    async def finish(self, attempt_id: UUID, *, failure_code: str | None = None):
        if failure_code is not None:
            identifier(failure_code)
        if self.conn.is_in_transaction():
            raise RuntimeError("watcher mutations must commit before returning")
        async with self.conn.transaction(isolation="read_committed"):
            await self.state(lock=True)
            row = await self.conn.fetchrow(
                """UPDATE watcher_attempt SET finished_at=clock_timestamp(), failure_code=$2,
                    settlement_id=nextval('watcher_settlement_seq')
                    WHERE attempt_id=$1 AND finished_at IS NULL RETURNING target,agent,project""",
                attempt_id,
                failure_code,
            )
            if not row:
                raise ValueError("attempt missing or already settled")
            # An interruption neither starts nor resets a streak of equal failures.
            # A release ends the streak: the owner has reviewed the failures before it.
            if failure_code is not None and failure_code not in INTERRUPTED:
                last = await self.conn.fetch(
                    """SELECT failure_code FROM watcher_attempt WHERE target=$1
                    AND finished_at IS NOT NULL
                    AND (failure_code IS NULL OR failure_code<>ALL($2::text[]))
                    AND settlement_id > coalesce((SELECT max(released_settlement)
                                                  FROM watcher_escalation WHERE target=$1), 0)
                    ORDER BY settlement_id DESC LIMIT 2""",
                    row["target"],
                    sorted(INTERRUPTED),
                )
                if len(last) == 2 and all(item["failure_code"] == failure_code for item in last):
                    await self._escalate(
                        row["target"],
                        row["agent"],
                        row["project"],
                        "repeated_failure",
                        failure_code,
                    )

        self._changed()


def can_view(handler, server):
    return (
        bool(server._keys)
        and len(handler.headers.get_all("X-API-Key") or []) == 1
        and handler._role() in {"viewer", "operator"}
    )


def route_stop(handler, server, parts):
    """The switch refuses new starts (launch_stop.COVERED). It never sends shell or scheduler commands."""
    resume = handler.command == "POST" and parts == ["resume"]
    report = handler.command == "GET" and parts in (["weekly"], ["status"])
    if (not resume and not report and parts != ["stop"]) or "?" in handler.path:
        return handler._deny(404, "not found")
    # The server lets a stop_reader key through for this one GET and nothing else (api.py).
    reader = handler._role() == STOP_READER
    if not reader and (
        not can_view(handler, server) or (report and handler._role() != "operator")
    ):
        return handler._deny(403, "authenticated viewer required")
    launcher = handler.headers.get("X-Herdr-Launcher", "")
    host = handler.headers.get("X-Herdr-Host", "")
    records = handler._role() in {STOP_READER, "operator"}
    source = server.repo._durable_history
    if not supports_console(source):
        return handler._deny(503, "watcher storage unavailable")
    requested = None
    generation = None
    actor = handler._principal()["id"]
    if resume:
        if handler._role() != "operator" or actor != server.watcher_stop_owner:
            return handler._deny(403, "configured owner required")
        body = handler._read_json(limit=1024)
        if (
            not isinstance(body, dict)
            or set(body) != {"decision_id", "generation", "confirmed"}
            or body["confirmed"] is not True
            or type(body["generation"]) is not int
            or body["generation"] < 0
            or not isinstance(body["decision_id"], str)
            or not re.fullmatch(r"dci-[0-9a-f]{32}", body["decision_id"])
        ):
            return handler._json({"error": "invalid pause confirmation"}, 400)
    elif handler.command != "GET":
        if handler.command != "POST" or handler._role() != "operator":
            return handler._deny(403, "operator required")
        body = handler._read_json(limit=1024)
        if not isinstance(body, dict) or type(body.get("stopped")) is not bool:
            return handler._json({"error": "explicit stop state required"}, 400)
        requested = body["stopped"]
        if set(body) != ({"stopped"} if requested else {"stopped", "generation"}):
            return handler._json({"error": "invalid watcher control fields"}, 400)
        if not requested:
            if actor != server.watcher_stop_owner:
                return handler._json({"error": "only the configured owner can release"}, 403)
            generation = body["generation"]
            if type(generation) is not int or generation < 0:
                return handler._json({"error": "invalid generation"}, 400)

    async def observed(conn, state):
        # Evidence is best effort: failing to store or read it must not change the answer about STOP.
        checks = []
        try:
            if launcher and records and handler.command == "GET" and not report:
                await record_check(conn, launcher, host, state)
            if not reader:
                checks = await recent_checks(conn)
        except Exception:
            log.warning("STOP launcher evidence unavailable", exc_info=True)
        return state if reader else {**state, **coverage(checks)}

    async def operate(conn):
        if report:
            from .watcher_reports import watcher_digest, watcher_status

            report_of = watcher_digest if parts == ["weekly"] else watcher_status
            return await observed(conn, await report_of(conn))
        gate = WatcherGate(conn, notify=server._broadcast)
        if resume:
            await gate.resume(body["decision_id"], owner=actor, generation=body["generation"])
            return await observed(conn, {"released": True, "decision_id": body["decision_id"]})
        if requested is None:
            return await observed(conn, await gate.state())
        return await observed(
            conn, await gate.set_stop(requested, actor=actor, expected_generation=generation))

    try:
        result = console_query(source, operate)
    except ValueError:
        if report:
            return handler._json({"error": "watcher report unavailable"}, 503)
        return handler._json({"error": "refresh watcher control state"}, 409)
    except Exception:
        return handler._json({"error": "watcher storage unavailable"}, 503)
    if requested is not None:
        server._broadcast(
            {
                "event_type": "WatcherAdmissionChanged",
                "entity_type": "watcher_control",
                "entity_id": "admission",
                "sequence": result["generation"],
                "payload": {k: result[k] for k in ("generation", "stopped")},
            }
        )
    if reader:
        return handler._json(result)
    return handler._json(
        {
            **result,
            "scope": "watcher_admission",
            "release_configured": bool(server.watcher_stop_owner),
        }
    )


def board_health(server, *, operator):
    async def read(conn):
        if operator:
            from .watcher_reports import watcher_status

            return await watcher_status(conn)
        return await WatcherGate(conn).state()

    try:
        return {"available": True, **console_query(server.repo._durable_history, read)}
    except Exception:
        return {"available": False, "stopped": None}
