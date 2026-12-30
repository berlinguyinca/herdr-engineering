"""Exception-only, batched decisions inbox for the management console (issue #1258).

Standalone typed domain logic: an item taxonomy that accepts only exception
class decisions, digest batching at scheduled times with a policy-gated urgency
override, immutable resolutions that carry the item's full context snapshot,
the approve-as-class handoff to policy classes, and a voice contract built on
the talk loop's show-then-confirm safeguard.

Persistence and HTTP are owned elsewhere; this module holds no storage.
Items are scoped to a project and milestone. Routine items never enter the
inbox: they are rejected at the boundary and belong in the audit log.
"""

from __future__ import annotations

import datetime as dt
import enum
import math
import re
import threading
import types
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

# --- taxonomy ----------------------------------------------------------------


class ItemKind(enum.StrEnum):
    """The only item types the inbox accepts. Anything else is routine."""

    OUT_OF_CLASS = "out_of_class"
    POLICY_CLASS_PROPOSAL = "policy_class_proposal"
    ESCALATION = "escalation"
    MONEY_DECISION = "money_decision"


class EscalationReason(enum.StrEnum):
    """Permitted escalation reasons (issue #1258 taxonomy)."""

    SELF_HEALING_CAP_EXHAUSTED = "self_healing_cap_exhausted"
    DISPATCH_UNACCEPTED = "dispatch_unaccepted"
    JUDGE_DOUBLE_FAIL = "judge_double_fail"
    SECURITY_SENSITIVE_ACTION = "security_sensitive_action"
    EMERGENCY_STOP = "emergency_stop"


class Resolution(enum.StrEnum):
    """One-tap resolutions."""

    APPROVE = "approve"
    DENY = "deny"
    APPROVE_AS_CLASS = "approve_as_class"


# Module-level aliases used across the codebase and tests.
POLICY_CLASS_PROPOSAL = ItemKind.POLICY_CLASS_PROPOSAL
ESCALATION = ItemKind.ESCALATION
MONEY_DECISION = ItemKind.MONEY_DECISION
SELF_HEALING_CAP_EXHAUSTED = EscalationReason.SELF_HEALING_CAP_EXHAUSTED
JUDGE_DOUBLE_FAIL = EscalationReason.JUDGE_DOUBLE_FAIL
SECURITY_SENSITIVE_ACTION = EscalationReason.SECURITY_SENSITIVE_ACTION
EMERGENCY_STOP = EscalationReason.EMERGENCY_STOP
APPROVE = Resolution.APPROVE
DENY = Resolution.DENY
APPROVE_AS_CLASS = Resolution.APPROVE_AS_CLASS

_URGENT_REASONS = frozenset(
    {EscalationReason.EMERGENCY_STOP, EscalationReason.SECURITY_SENSITIVE_ACTION}
)

# --- errors ------------------------------------------------------------------


class InboxError(Exception):
    """Base for decisions-inbox domain errors."""


class TaxonomyRejected(InboxError):
    """A draft is not an exception-class decision and belongs in the audit log."""

    def __init__(self, reason: str, *, audit_route: str = "audit_log") -> None:
        super().__init__(reason)
        self.reason = reason
        self.audit_route = audit_route


class RoutineItemRejected(TaxonomyRejected):
    """A routine item that must be routed to the audit log, not the inbox."""


class ItemAlreadyResolved(InboxError):
    """The item already carries a resolution; resolutions are immutable."""


class VoiceConfirmRequired(InboxError):
    """A voice resolution was attempted without a fresh show-then-confirm."""


# --- value objects -----------------------------------------------------------


def _frozen(value: object, depth: int = 0) -> object:
    """Deep-copy and freeze mappings so a snapshot can never be mutated later."""
    if depth > 8:
        raise TaxonomyRejected("context nested too deeply")
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TaxonomyRejected("context keys must be text")
        return types.MappingProxyType({k: _frozen(v, depth + 1) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(v, depth + 1) for v in value)
    if (
        value is None
        or type(value) in (bool, int, str)
        or (type(value) is float and math.isfinite(value))
    ):
        return value
    raise TaxonomyRejected("context must be JSON data")


def _same_context(left: object, right: object) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_same_context(left[k], right[k]) for k in left)
    if isinstance(left, tuple) and isinstance(right, tuple):
        return len(left) == len(right) and all(
            _same_context(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _instant(at: dt.datetime):
    if not isinstance(at, dt.datetime) or at.utcoffset() is None:
        raise InboxError("timestamp must include its timezone")
    return at.astimezone(dt.UTC)


def _label(text: str, length: int):
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > length
        or not text.isprintable()
    ):
        raise TaxonomyRejected("a bounded one-line value is required")
    return text


@dataclass(frozen=True)
class DecisionDraft:
    """Producer input: an event that may or may not qualify for the inbox."""

    kind: ItemKind | str
    title: str
    one_line_consequence: str
    project_id: str
    milestone_id: str
    context: Mapping[str, object] = field(default_factory=dict)
    escalation_reason: EscalationReason | str | None = None
    amount: int | None = None
    currency: str | None = None
    class_ceiling: int | None = None
    proposed_class: str | None = None
    urgent: bool = False


@dataclass(frozen=True)
class InboxItem:
    """An accepted exception item, immutable once submitted."""

    decision_id: str
    kind: ItemKind
    title: str
    one_line_consequence: str
    project_id: str
    milestone_id: str
    context: Mapping[str, object]
    created_at: dt.datetime
    urgent: bool
    escalation_reason: EscalationReason | None = None
    amount: int | None = None
    currency: str | None = None
    class_ceiling: int | None = None
    proposed_class: str | None = None


@dataclass(frozen=True)
class ClassApprovalHandoff:
    """Payload handed to the policy-classes subsystem on approve-as-class."""

    target: str
    decision_id: str
    proposed_class: str
    project_id: str
    milestone_id: str


@dataclass(frozen=True)
class ResolutionRecord:
    """An immutable resolution with the item's full context snapshot for audit."""

    decision_id: str
    resolution: Resolution
    resolved_by: str
    resolved_at: dt.datetime
    item_context: Mapping[str, object]
    snapshot: InboxItem
    via_voice: bool = False
    handoff: ClassApprovalHandoff | None = None


@dataclass(frozen=True)
class Digest:
    """A batch presented at a scheduled time, with a badge count for clients."""

    generated_at: dt.datetime
    items: tuple[InboxItem, ...]
    badge_count: int
    urgent_first: tuple[InboxItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VoiceReadoutEntry:
    """What the app needs to read one item aloud."""

    decision_id: str
    short_title: str
    one_line_consequence: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class VoiceReadout:
    """Batch summary plus per-item read-aloud payloads for the talk loop."""

    generated_at: dt.datetime
    summary: str
    items: tuple[VoiceReadoutEntry, ...]


@dataclass(frozen=True)
class DigestSchedule:
    """When digests are presented, and whether urgency override is allowed."""

    times: tuple[dt.time, ...]
    tz: dt.tzinfo
    urgency_override_enabled: bool

    def __post_init__(self):
        if (
            type(self.urgency_override_enabled) is not bool
            or not self.times
            or not isinstance(self.tz, dt.tzinfo)
        ):
            raise InboxError("invalid delivery policy")
        if any(
            not isinstance(t, dt.time) or t.tzinfo is not None or t.second or t.microsecond
            for t in self.times
        ):
            raise InboxError("digest times must be local hour and minute values")

    def is_digest_time(self, at: dt.datetime) -> bool:
        return (
            _instant(at).astimezone(self.tz).time().replace(second=0, microsecond=0) in self.times
        )


def default_schedule() -> DigestSchedule:
    """Default morning + evening digest times with the urgency override off."""
    return DigestSchedule(
        times=(dt.time(8, 0), dt.time(18, 0)), tz=dt.UTC, urgency_override_enabled=False
    )


# --- inbox --------------------------------------------------------------------


class DecisionInbox:
    """Exception-only inbox: accepts classified items, batches them, resolves them."""

    def __init__(self, schedule: DigestSchedule | None = None) -> None:
        self._schedule = schedule or default_schedule()
        self._lock = threading.RLock()
        self._items: dict[str, InboxItem] = {}
        self._sources: dict[str, str] = {}
        self._resolutions: dict[str, ResolutionRecord] = {}
        # Pending show-then-confirm authorisations for voice resolutions.
        self._confirmations: dict[str, tuple[Resolution, dt.datetime, str]] = {}

    # -- intake ---------------------------------------------------------------

    @property
    def schedule(self) -> DigestSchedule:
        return self._schedule

    def submit(
        self, draft: DecisionDraft, *, at: dt.datetime, source_ref: str | None = None
    ) -> InboxItem:
        """Classify a draft; raise if it is not an exception-class decision."""
        at = _instant(at)
        kind = _coerce_kind(draft.kind)
        _label(draft.title, 160)
        _label(draft.one_line_consequence, 320)
        _label(draft.project_id, 160)
        _label(draft.milestone_id, 160)
        if draft.proposed_class is not None:
            _label(draft.proposed_class, 160)
        if not isinstance(draft.context, Mapping) or type(draft.urgent) is not bool:
            raise TaxonomyRejected("invalid context or urgency")
        if kind is not ItemKind.MONEY_DECISION and any(
            x is not None for x in (draft.amount, draft.currency, draft.class_ceiling)
        ):
            raise TaxonomyRejected("only spending decisions can carry amounts")
        if kind is ItemKind.ESCALATION:
            reason = _coerce_reason(draft.escalation_reason)
            if reason is None:
                raise TaxonomyRejected("escalation requires a known escalation_reason")
        elif draft.escalation_reason is not None:
            # Only escalations carry a reason; a reason on any other kind is out-of-taxonomy.
            raise TaxonomyRejected("escalation_reason is only valid on escalation items")
        else:
            reason = None

        if kind is ItemKind.MONEY_DECISION:
            if (
                type(draft.amount) is not int
                or type(draft.class_ceiling) is not int
                or min(draft.amount, draft.class_ceiling) < 0
            ):
                raise TaxonomyRejected("use nonnegative integer minor units")
            if not isinstance(draft.currency, str) or not re.fullmatch("[A-Z]{3}", draft.currency):
                raise TaxonomyRejected("money decision requires a currency code")
            if draft.amount <= draft.class_ceiling:
                raise RoutineItemRejected(
                    "money decision at or below class ceiling is routine; route to audit log"
                )

        urgent = (
            bool(draft.urgent)
            and self._schedule.urgency_override_enabled
            and reason in _URGENT_REASONS
        )

        item = InboxItem(
            decision_id=f"dci-{uuid.uuid4().hex}",
            kind=kind,
            title=draft.title,
            one_line_consequence=draft.one_line_consequence,
            project_id=draft.project_id,
            milestone_id=draft.milestone_id,
            context=_frozen(draft.context),  # type: ignore[arg-type]
            created_at=at,
            urgent=urgent,
            escalation_reason=reason,
            amount=draft.amount,
            currency=draft.currency,
            class_ceiling=draft.class_ceiling,
            proposed_class=draft.proposed_class,
        )
        with self._lock:
            if source_ref is not None:
                _label(source_ref, 256)
                if source_ref in self._sources:
                    existing = self._items[self._sources[source_ref]]
                    if replace(
                        item, decision_id=existing.decision_id, created_at=existing.created_at
                    ) != existing or not _same_context(existing.context, item.context):
                        raise InboxError("source reference already used for a different decision")
                    return existing
                self._sources[source_ref] = item.decision_id
            self._items[item.decision_id] = item
        return item

    # -- batching -------------------------------------------------------------

    def restore_pending(self, decision_id: str, draft: DecisionDraft, *, at: dt.datetime) -> None:
        """Revalidate a stored snapshot, retaining its database identity."""
        with self._lock:
            if self._items or not re.fullmatch("dci-[0-9a-f]{32}", decision_id):
                raise InboxError("restore needs an empty inbox and valid identity")
            item = self.submit(draft, at=at)
            self._items = {decision_id: replace(item, decision_id=decision_id)}

    def pending_items(self) -> tuple[InboxItem, ...]:
        with self._lock:
            return tuple(v for i, v in self._items.items() if i not in self._resolutions)

    def pending_count(self) -> int:
        return len(self.pending_items())

    def is_digest_time(self, at: dt.datetime) -> bool:
        return self._schedule.is_digest_time(at)

    def build_digest(self, at: dt.datetime) -> Digest:
        at = _instant(at)
        pending = tuple(i for i in self.pending_items() if i.created_at <= at)
        urgent = tuple(i for i in pending if i.urgent)
        visible = pending if self.is_digest_time(at) else urgent
        return Digest(generated_at=at, items=visible, badge_count=len(visible), urgent_first=urgent)

    # -- resolutions ----------------------------------------------------------

    def resolve(
        self,
        decision_id: str,
        resolution: Resolution,
        *,
        resolved_by: str,
        at: dt.datetime,
    ) -> ResolutionRecord:
        with self._lock:
            return self._record(decision_id, resolution, resolved_by, at, False)

    def _record(
        self,
        decision_id: str,
        resolution: Resolution,
        resolved_by: str,
        at: dt.datetime,
        via_voice: bool,
    ) -> ResolutionRecord:
        at = _instant(at)
        _label(resolved_by, 160)
        if not isinstance(resolution, Resolution):
            raise InboxError("invalid resolution")
        item = self._items.get(decision_id)
        if item is None:
            raise InboxError(f"unknown item {decision_id!r}")
        if decision_id in self._resolutions:
            raise ItemAlreadyResolved(f"item {decision_id!r} is already resolved")

        if at < item.created_at:
            raise InboxError("resolution predates decision")
        handoff: ClassApprovalHandoff | None = None
        if resolution is Resolution.APPROVE_AS_CLASS:
            if not item.proposed_class:
                raise TaxonomyRejected("approve-as-class requires a proposed_class on the item")
            handoff = ClassApprovalHandoff(
                target="policy-classes",
                decision_id=decision_id,
                proposed_class=item.proposed_class,
                project_id=item.project_id,
                milestone_id=item.milestone_id,
            )

        record = ResolutionRecord(
            decision_id=decision_id,
            resolution=resolution,
            resolved_by=resolved_by,
            resolved_at=at,
            item_context=item.context,
            snapshot=item,
            via_voice=via_voice,
            handoff=handoff,
        )
        self._resolutions[decision_id] = record
        self._confirmations.pop(decision_id, None)
        return record

    # -- voice contract -------------------------------------------------------

    def voice_readout(self, *, at: dt.datetime) -> VoiceReadout:
        # An operator asking for a readout is distinct from an unsolicited alert.
        at = _instant(at)
        pending = tuple(i for i in self.pending_items() if i.created_at <= at)
        entries = tuple(
            VoiceReadoutEntry(
                decision_id=i.decision_id,
                short_title=i.title[:80],
                one_line_consequence=i.one_line_consequence,
                options=tuple(
                    r.value for r in Resolution if r != APPROVE_AS_CLASS or i.proposed_class
                ),
            )
            for i in pending
        )
        summary = f"{len(pending)} decision{'s' if len(pending) != 1 else ''} waiting on you"
        return VoiceReadout(generated_at=at, summary=summary, items=entries)

    def show_voice_confirmation(
        self, decision_id: str, resolution: Resolution, *, actor: str, at: dt.datetime
    ) -> None:
        with self._lock:
            item = self._items.get(decision_id)
            if (
                item is None
                or _instant(at) < item.created_at
                or not isinstance(resolution, Resolution)
            ):
                raise InboxError("invalid confirmation")
            if decision_id in self._resolutions:
                raise ItemAlreadyResolved(decision_id)
            if resolution == APPROVE_AS_CLASS and not item.proposed_class:
                raise TaxonomyRejected("no class proposal")
            self._confirmations[decision_id] = (resolution, _instant(at), _label(actor, 160))

    def resolve_by_voice(
        self, decision_id: str, resolution: Resolution, *, resolved_by: str, at: dt.datetime
    ) -> ResolutionRecord:
        with self._lock:
            pending = self._confirmations.pop(decision_id, None)
            if (
                pending is None
                or pending[0] is not resolution
                or pending[2] != resolved_by
                or not dt.timedelta(0) <= _instant(at) - pending[1] <= dt.timedelta(minutes=5)
            ):
                raise VoiceConfirmRequired("show this decision and the selected option again")
            return self._record(decision_id, resolution, resolved_by, at, True)


def _coerce_kind(value: object) -> ItemKind:
    if value == "chat_ping":
        raise RoutineItemRejected("routine chat ping, route to audit log")
    try:
        return ItemKind(value)
    except ValueError:
        raise TaxonomyRejected(
            f"routine kind {value!r} is not an inbox item type; route to audit log"
        ) from None


def _coerce_reason(value: object) -> EscalationReason | None:
    if value is None:
        return None
    try:
        return EscalationReason(value)
    except ValueError:
        raise TaxonomyRejected(f"unknown escalation_reason {value!r}") from None
