"""Proposal board for project intelligence (spec 04 "Actions").

``ActionBoard`` records proposals only. An approval binds approver, exact payload hash, expected resource
version and expiry; any mismatch refuses. Nothing here executes an action: execution stays with the existing
services (ci_fix, review_gate) behind ``repair_policy`` — an approved proposal is permission to ask them.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import project_intelligence as pi


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class Proposal:
    id: str
    org_id: str
    requester: str
    action: str
    payload: dict
    payload_sha256: str
    resource_version: int
    expires_at: datetime
    state: str = "awaiting_approval"      # awaiting_approval | approved | executing | executed | failed | refused | expired
    approver: str | None = None
    rollback_available: bool = False
    history: list[str] = field(default_factory=list)


ACTIONS = frozenset({"request_ci_repair", "ci_rerun", "propose_issue", "link_entities", "pause_ingestion"})


class ActionBoard:
    def __init__(self, clock=lambda: datetime.now(UTC), ttl: timedelta = timedelta(minutes=30)):
        self._clock, self._ttl = clock, ttl
        self._p: dict[str, Proposal] = {}
        self.on_new: Callable[[Proposal], None] | None = None     # told of each NEW proposal (never an idempotent repeat)
        self._idem: dict[tuple[str, str, str], str] = {}

    def request(self, *, org_id: str, requester: str, action: str, payload: dict, resource_version: int,
                rollback_available: bool = False, idempotency_key: str | None = None) -> Proposal:
        if action not in ACTIONS:
            raise pi.IntelligenceError(f"action {action!r} is not allowed")
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not 0 < len(idempotency_key) <= 64:
                raise pi.IntelligenceError("idempotency key must be 1-64 characters")
            known = self._p.get(self._idem.get((org_id, requester, idempotency_key), ""))
            if known is not None:
                if known.payload_sha256 != payload_hash(payload) or known.action != action:
                    raise pi.Conflict("idempotency key was already used for a different request")
                return known
        p = Proposal("act_" + uuid.uuid4().hex, org_id, requester, action, payload, payload_hash(payload), resource_version,
                     self._clock() + self._ttl, rollback_available=rollback_available)
        self._p[p.id] = p
        if idempotency_key is not None:
            self._idem[(org_id, requester, idempotency_key)] = p.id
        if self.on_new is not None:
            try:
                self.on_new(p)
            except Exception:  # noqa: BLE001 - a listener must never break filing a proposal
                pass
        return p

    def approve(self, proposal_id: str, *, approver: str, org_id: str, payload_sha256: str, resource_version: int,
                allow_self: bool = False) -> Proposal:
        p = self._p.get(proposal_id)
        if p is None or p.org_id != org_id:
            raise pi.NotFound("proposal")
        if p.state != "awaiting_approval":
            raise pi.Conflict(f"proposal is {p.state}")
        if self._clock() > p.expires_at:
            p.state = "expired"
            raise pi.Conflict("approval window expired")
        # A bad attempt is recorded but never changes the state: otherwise any operator could kill a pending proposal
        # with one wrong hash. Only a matching approval by someone else, a rejection, or expiry ends it.
        if approver == p.requester and not allow_self:     # allow_self: single-operator mode only
            p.history.append("self-approval refused")
            raise pi.Conflict("requester cannot approve their own proposal")
        if payload_sha256 != p.payload_sha256 or resource_version != p.resource_version:
            p.history.append("approval did not match the exact payload/version")
            raise pi.Conflict("approval does not match the proposed payload or resource version")
        p.state, p.approver = "approved", approver
        return p


    def get(self, proposal_id: str, org_id: str) -> Proposal:
        p = self._p.get(proposal_id)
        if p is None or p.org_id != org_id:
            raise pi.NotFound("proposal")
        return p

    def reject(self, proposal_id: str, *, approver: str, org_id: str) -> Proposal:
        p = self._p.get(proposal_id)
        if p is None or p.org_id != org_id:
            raise pi.NotFound("proposal")
        if p.state != "awaiting_approval":
            raise pi.Conflict(f"proposal is {p.state}")
        p.state = "refused"
        p.history.append(f"rejected by {approver}")
        return p

    def pending(self, org_id: str) -> list[Proposal]:
        """Awaiting proposals for an org; expired ones are marked and dropped from the list."""
        now, out = self._clock(), []
        for p in list(self._p.values()):          # a snapshot: requests may insert from other threads
            if p.org_id != org_id:
                continue
            if p.state == "awaiting_approval" and now > p.expires_at:
                p.state = "expired"
            if p.state == "awaiting_approval":
                out.append(p)
        return out
