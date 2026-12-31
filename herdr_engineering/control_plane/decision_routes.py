"""Authenticated decisions backed by the private planning database."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import uuid
from collections.abc import Mapping
from dataclasses import asdict, fields, replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import class_lifecycle, policy_classes
from .console_storage import console_query
from .decision_inbox import (
    DecisionDraft,
    DecisionInbox,
    DigestSchedule,
    InboxError,
    ItemAlreadyResolved,
    Resolution,
    RoutineItemRejected,
    VoiceConfirmRequired,
    _frozen,
    _label,
    default_schedule,
)
from .project_planning import TENANT
from .projection_history import DurableHistoryUnavailable
from .redact import redact_payload, redact_text

PENDING = """ FROM console_decision d
    WHERE tenant_id=$1 AND NOT routine AND (visible_until IS NULL OR visible_until>clock_timestamp()) AND NOT EXISTS
    (SELECT FROM console_resolution r WHERE r.tenant_id=d.tenant_id AND r.decision_id=d.decision_id)"""


class ProposalConflict(InboxError):
    """The source decision remains pending for a different resolution."""


def schedule_from(config):
    if config is None:
        return default_schedule()
    if not isinstance(config, dict) or config.keys() - {"times", "tz", "urgency_override_enabled"}:
        raise ValueError("invalid console decision schedule")
    slots = config.get("times", ["08:00", "18:00"])
    if (
        not isinstance(slots, list)
        or not 1 <= len(slots) <= 24
        or not all(isinstance(t, str) and re.fullmatch("[0-9]{2}:[0-9]{2}", t) for t in slots)
    ):
        raise ValueError("invalid console decision times")
    try:
        return DigestSchedule(
            tuple(time.fromisoformat(t) for t in slots),
            ZoneInfo(config.get("tz", "UTC")),
            config.get("urgency_override_enabled", False),
        )
    except (TypeError, ValueError, InboxError, ZoneInfoNotFoundError):
        raise ValueError("invalid console decision schedule") from None


def _plain(value):
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


def _sensitive_key(value):
    if isinstance(value, dict):
        return any(
            redact_text(key) != key or _sensitive_key(nested) for key, nested in value.items()
        )
    if isinstance(value, list):
        return any(_sensitive_key(entry) for entry in value)
    return False


def _snapshot(draft):
    data = {f.name: getattr(draft, f.name) for f in fields(DecisionDraft)}
    data["context"] = _plain(_frozen(data["context"]))
    if redact_payload(data) != data or _sensitive_key(data):
        raise InboxError("decision must not contain credentials")
    raw = json.dumps(data, sort_keys=True, allow_nan=False)
    if len(raw) > 65536:
        raise InboxError("decision snapshot too large")
    return raw


def submit_action(
    server, draft: DecisionDraft, request: policy_classes.ActionRequest, *, source_ref: str
) -> str:
    """Trusted producer path for a priced one-off action. No class is active on submission."""
    if (
        draft.kind != "out_of_class"
        or draft.proposed_class is not None
        or request.project != draft.project_id
        or request.milestone != draft.milestone_id
        or "approval_request" in draft.context
    ):
        raise ValueError("action and decision scope must agree")
    proposed = policy_classes.propose_from_approval(
        {
            "id": "pending",
            "actor": request.actor,
            "action_type": request.action_type,
            "target": request.target,
            "cost": request.estimated_cost,
            "currency": request.currency,
            "at": request.at,
            "project": request.project,
            "milestone": request.milestone,
        },
        history=(),
        now=datetime.now(UTC).timestamp(),
    )
    terms = {
        "name": proposed.name,
        "action_types": list(proposed.action_types),
        "scope": {key: list(value) for key, value in asdict(proposed.scope).items() if value},
        "project": proposed.project,
        "milestone": proposed.milestone,
        "spend_ceiling": proposed.ceiling.cap,
        "currency": proposed.ceiling.currency,
        "window_seconds": proposed.window.seconds,
    }
    keys = set(server._keys)
    if server.ci_fix is not None:
        keys.add(server.ci_fix_config["agent_api_key"])
    context = {**draft.context, "approval_request": {"actor": request.actor, "at": request.at}}
    class_lifecycle._validate(
        "propose",
        {**terms, "request": context["approval_request"]},
        keys,
        server.fleet_config.current() if server.fleet_config else None,
    )
    class_lifecycle._apply(None, "propose", request.actor, proposed.created_at, terms)
    key = server.decisions._submit(
        replace(draft, proposed_class=proposed.name, context=context),
        source_ref=source_ref,
        proposal=terms,
    )
    if not key:
        raise InboxError("one-off decision was not queued")
    return key


def _summary(row):
    item = json.loads(row["snapshot"])
    item.pop("context", None)
    item.update(
        decision_id=row["decision_id"],
        created_at=row["created_at"].isoformat(),
        urgent=row["urgent"],
        options=[
            r.value
            for r in Resolution
            if r != Resolution.APPROVE_AS_CLASS or item.get("proposed_class")
        ],
    )
    return redact_payload(item)


class DecisionService:
    """Only trusted server producers can submit. Operator requests can read and resolve."""

    def __init__(self, repo, notify, schedule=None):
        self.repo = repo
        self.notify = notify
        self.schedule = schedule or default_schedule()
        self._lock = threading.Lock()
        self._last_delivery = None

    def tick(self, at):
        if not self.schedule.is_digest_time(at):
            return False
        slot = at.astimezone(self.schedule.tz).strftime("%Y-%m-%d %H:%M")
        with self._lock:
            if slot == self._last_delivery:
                return False
            pending = self.read("count")["count"]
            self._last_delivery = slot
        if pending:
            self._changed()
        return bool(pending)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.tick(datetime.now(UTC))
            except DurableHistoryUnavailable:
                pass
            stop.wait(20)

    def _run(self, operation, *args):
        source = self.repo._durable_history
        if source is None:
            raise DurableHistoryUnavailable("decision storage unavailable")

        async def execute(conn):
            async with conn.transaction():
                return await operation(conn, *args)

        try:
            return console_query(source, execute)
        except (InboxError, KeyError):
            raise
        except Exception as exc:
            raise DurableHistoryUnavailable(type(exc).__name__) from None

    def _changed(self):
        self.notify(
            {
                "entity_type": "decision_inbox",
                "event_type": "DecisionInboxChanged",
                "entity_id": "pending",
                "sequence": 0,
                "payload": {},
            }
        )

    def submit(self, draft: DecisionDraft, *, source_ref: str) -> str | None:
        return self._submit(draft, source_ref=source_ref, proposal=None)

    def _submit(self, draft, *, source_ref, proposal):
        _label(source_ref, 256)
        if redact_text(source_ref) != source_ref:
            raise InboxError("source reference must not contain credentials")
        raw = _snapshot(draft)
        try:
            # Persist eligibility, then apply the operator's current override on every read.
            item = DecisionInbox(replace(self.schedule, urgency_override_enabled=True)).submit(
                DecisionDraft(**json.loads(raw)), at=datetime.now(UTC)
            )
        except RoutineItemRejected:
            item = None
        if proposal is not None:
            raw = json.dumps(
                {**json.loads(raw), "class_proposal": proposal}, sort_keys=True, allow_nan=False
            )
            if len(raw) > 65536:
                raise InboxError("decision snapshot too large")
        key, created = self._run(self._insert, source_ref, raw, item)
        if item and created and item.urgent and self.schedule.urgency_override_enabled:
            self._changed()
        return key if item else None

    @staticmethod
    async def _insert(conn, source, raw, item):
        key = item.decision_id if item else "audit-" + uuid.uuid4().hex
        inserted = await conn.fetchval(
            """INSERT INTO console_decision
            (tenant_id,decision_id,source_ref,routine,urgent,snapshot) VALUES ($1,$2,$3,$4,$5,$6)
            ON CONFLICT (tenant_id,source_ref) DO NOTHING RETURNING decision_id""",
            TENANT,
            key,
            source,
            item is None,
            bool(item and item.urgent),
            raw,
        )
        if inserted:
            return key, True
        row = await conn.fetchrow(
            "SELECT decision_id,snapshot FROM console_decision WHERE tenant_id=$1 AND source_ref=$2",
            TENANT,
            source,
        )
        if json.dumps(json.loads(row["snapshot"]), sort_keys=True) != raw:
            raise InboxError("source reference already used for a different decision")
        return row["decision_id"], False

    async def _read(self, conn, mode):
        if mode == "dispatches":
            from .router_evidence import snapshot
            return await snapshot(conn)
        if mode == "count":
            return {"count": await conn.fetchval("SELECT count(*)" + PENDING, TENANT)}
        now = await conn.fetchval("SELECT clock_timestamp()")
        urgent_only = mode == "digest" and not self.schedule.is_digest_time(now)
        rows = await conn.fetch(
            """SELECT decision_id,created_at,(urgent AND $3::boolean) AS urgent,snapshot,
            count(*) OVER () AS total"""
            + PENDING
            + """ AND (NOT $2::boolean OR (urgent AND $3::boolean))
            ORDER BY (d.urgent AND $3::boolean) DESC,created_at,decision_id LIMIT 100""",
            TENANT,
            urgent_only,
            self.schedule.urgency_override_enabled,
        )
        items = [_summary(row) for row in rows]
        count = rows[0]["total"] if rows else 0
        result = {
            "count": count,
            "truncated": count > len(items),
            "items": items,
            "as_of": now.isoformat(),
        }
        if mode == "voice":
            result["summary"] = f"{count} decision{'s' if count != 1 else ''} waiting on you"
            result["items"] = [
                {
                    "decision_id": i["decision_id"],
                    "short_title": i["title"][:80],
                    "one_line_consequence": i["one_line_consequence"],
                    "options": i["options"],
                }
                for i in items
            ]
        return result

    def read(self, mode):
        return self._run(self._read, mode)

    def change(self, key, action, actor, body):
        if not isinstance(body, dict) or not isinstance(body.get("resolution"), str):
            raise InboxError("invalid decision request")
        choice = Resolution(body["resolution"])
        if action == "show":
            if set(body) != {"resolution"}:
                raise InboxError("invalid confirmation")
        elif (
            body.get("via") not in ("tap", "voice")
            or set(body) - {"resolution", "via", "confirmation"}
            or (body["via"] == "tap" and "confirmation" in body)
        ):
            raise InboxError("invalid resolution channel")
        result = self._run(self._change, key, action, actor, choice, body)
        if result is None:
            raise VoiceConfirmRequired(key)
        if action == "resolve":
            self._changed()
        return result

    async def _change(self, conn, key, action, actor, choice, body):
        row = await conn.fetchrow(
            """SELECT decision_id,snapshot,created_at,urgent,visible_until FROM console_decision
            WHERE tenant_id=$1 AND decision_id=$2 AND NOT routine AND (visible_until IS NULL OR visible_until>clock_timestamp()) FOR UPDATE""",
            TENANT,
            key,
        )
        if row is None:
            raise KeyError(key)
        if await conn.fetchval(
            "SELECT 1 FROM console_resolution WHERE tenant_id=$1 AND decision_id=$2", TENANT, key
        ):
            raise ItemAlreadyResolved(key)
        now = await conn.fetchval("SELECT clock_timestamp()")
        if row["visible_until"] is not None and row["visible_until"] <= now:
            raise KeyError(key)
        inbox = DecisionInbox(self.schedule)
        stored = json.loads(row["snapshot"])
        proposal = stored.pop("class_proposal", None)
        inbox.restore_pending(key, DecisionDraft(**stored), at=row["created_at"])
        if action == "show":
            inbox.show_voice_confirmation(key, choice, actor=actor, at=now)
            token = secrets.token_urlsafe(32)
            await conn.execute(
                """INSERT INTO console_voice_challenge
                (tenant_id,decision_id,actor,resolution,proof,shown_at) VALUES ($1,$2,$3,$4,$5,$6)
                ON CONFLICT(tenant_id,decision_id,actor) DO UPDATE SET
                resolution=excluded.resolution,proof=excluded.proof,shown_at=excluded.shown_at""",
                TENANT,
                key,
                actor,
                choice.value,
                hashlib.sha256(token.encode()).digest(),
                now,
            )
            return {
                **_summary(row),
                "urgent": row["urgent"] and self.schedule.urgency_override_enabled,
                "resolution": choice.value,
                "confirmation": token,
                "expires_in_seconds": 300,
            }
        if body["via"] == "voice":
            token = body.get("confirmation")
            if not isinstance(token, str) or not 1 <= len(token) <= 128:
                raise VoiceConfirmRequired(key)
            challenge = await conn.fetchrow(
                """DELETE FROM console_voice_challenge WHERE tenant_id=$1 AND decision_id=$2
                   AND actor=$3 AND proof=$4 RETURNING shown_at,resolution""",
                TENANT,
                key,
                actor,
                hashlib.sha256(token.encode()).digest(),
            )
            # Return normally so a mismatched choice consumes this proof even
            # though the HTTP caller receives a conflict after commit.
            if not challenge or challenge["resolution"] != choice.value:
                return None
            shown = challenge["shown_at"]
            if not timedelta(0) <= now - shown <= timedelta(minutes=5):
                return None
            inbox.show_voice_confirmation(key, choice, actor=actor, at=shown)
            record = inbox.resolve_by_voice(key, choice, resolved_by=actor, at=now)
        else:
            record = inbox.resolve(key, choice, resolved_by=actor, at=now)
        handoff = asdict(record.handoff) if record.handoff else None
        created = None
        if handoff and proposal is not None:
            if handoff["proposed_class"] != proposal["name"]:
                raise InboxError("proposal mismatch")
            try:
                created = await class_lifecycle._operation(
                    conn, "propose", proposal["name"], actor, proposal
                )
            except class_lifecycle.VersionConflict as exc:
                raise ProposalConflict("review the existing policy class") from exc
            except class_lifecycle.CatalogFull as exc:
                raise ProposalConflict(str(exc)) from exc
            except ValueError as exc:
                raise InboxError("invalid proposal") from exc
        await conn.execute(
            """INSERT INTO console_resolution
            (tenant_id,decision_id,actor,resolution,via_voice,snapshot,handoff,resolved_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
            TENANT,
            key,
            actor,
            choice.value,
            record.via_voice,
            row["snapshot"],
            json.dumps(handoff) if handoff else None,
            now,
        )
        return {
            "decision_id": key,
            "resolution": choice.value,
            "resolved_at": now.isoformat(),
            "class_requested": bool(handoff),
            **({"proposal": created} if created else {}),
        }


def operator(handler, server):
    return bool(
        server._keys
        and len(handler.headers.get_all("X-API-Key") or []) == 1
        and handler._role() == "operator"
    )


def route(handler, server, parts):
    if not operator(handler, server):
        return handler._deny(403, "authenticated operator required")
    if "?" in handler.path:
        return handler._deny(400, "unsupported filter")
    try:
        if handler.command == "GET" and (
            not parts or len(parts) == 1 and parts[0] in ("count", "voice", "digest", "dispatches")
        ):
            return handler._json(server.decisions.read(parts[0] if parts else "list"))
        if (
            handler.command == "POST"
            and len(parts) == 2
            and re.fullmatch("dci-[0-9a-f]{32}", parts[0])
            and parts[1] in ("show", "resolve")
        ):
            return handler._json(
                server.decisions.change(
                    *parts, handler._principal()["id"], handler._read_json(limit=2048)
                )
            )
        return handler._deny(404, "not found")
    except ProposalConflict as exc:
        return handler._json({"error": str(exc)}, 409)
    except (ItemAlreadyResolved, VoiceConfirmRequired):
        return handler._json({"error": "refresh the decision and confirm again"}, 409)
    except (InboxError, ValueError):
        return handler._json({"error": "invalid decision request"}, 400)
    except DurableHistoryUnavailable:
        return handler._json({"error": "decision storage unavailable"}, 503)
