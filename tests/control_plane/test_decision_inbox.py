"""Domain tests for the exception-only, batched decisions inbox (issue #1258).

Standalone typed domain logic: item taxonomy, digest timing, immutable
resolutions, approve-as-class handoff and the voice show-then-confirm
contract. Persistence and HTTP are owned elsewhere and not exercised here.
"""

from __future__ import annotations

import datetime as dt

import pytest

from herdr_engineering.control_plane.decision_inbox import (
    APPROVE,
    APPROVE_AS_CLASS,
    DENY,
    EMERGENCY_STOP,
    ESCALATION,
    JUDGE_DOUBLE_FAIL,
    MONEY_DECISION,
    POLICY_CLASS_PROPOSAL,
    SECURITY_SENSITIVE_ACTION,
    SELF_HEALING_CAP_EXHAUSTED,
    ClassApprovalHandoff,
    DecisionDraft,
    DecisionInbox,
    DigestSchedule,
    InboxError,
    ItemAlreadyResolved,
    ItemKind,
    Resolution,
    ResolutionRecord,
    RoutineItemRejected,
    TaxonomyRejected,
    VoiceConfirmRequired,
    VoiceReadout,
    default_schedule,
)

TZ = dt.UTC
MORNING = dt.time(8, 0)
EVENING = dt.time(18, 0)


def _at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def _draft(**overrides: object) -> DecisionDraft:
    base: dict[str, object] = {
        "kind": ESCALATION,
        "escalation_reason": JUDGE_DOUBLE_FAIL,
        "title": "Judge double-FAIL on milestone 'q4-close'",
        "one_line_consequence": "Milestone stays blocked until approved",
        "project_id": "herdr-console",
        "milestone_id": "q4-close",
        "context": {"agent": "reviewer-3", "judge_run": "j-19"},
    }
    base.update(overrides)
    return DecisionDraft(**base)  # type: ignore[arg-type]


# --- taxonomy rejection -----------------------------------------------------


def test_only_exception_item_kinds_are_accepted() -> None:
    inbox = DecisionInbox()
    inbox.submit(_draft(kind=POLICY_CLASS_PROPOSAL, escalation_reason=None), at=_at(1, 9))
    inbox.submit(_draft(kind=ESCALATION, escalation_reason=JUDGE_DOUBLE_FAIL), at=_at(1, 9))
    inbox.submit(
        _draft(
            kind=MONEY_DECISION,
            escalation_reason=None,
            amount=500,
            currency="EUR",
            class_ceiling=100,
        ),
        at=_at(1, 9),
    )
    inbox.submit(_draft(kind="out_of_class", escalation_reason=None), at=_at(1, 9))
    assert inbox.pending_count() == 4


def test_routine_kinds_are_rejected_and_routed_to_the_audit_log() -> None:
    inbox = DecisionInbox()
    with pytest.raises(TaxonomyRejected) as excinfo:
        inbox.submit(
            DecisionDraft(
                kind="chat_ping",
                title="hi",
                one_line_consequence="none",
                project_id="p",
                milestone_id="m",
                context={},
            ),
            at=_at(1, 9),
        )
    rejection = excinfo.value
    assert rejection.reason.startswith("routine")
    assert rejection.audit_route == "audit_log"
    assert inbox.pending_count() == 0


def test_unknown_kind_is_rejected() -> None:
    inbox = DecisionInbox()
    with pytest.raises(TaxonomyRejected):
        inbox.submit(
            DecisionDraft(
                kind="something_new",
                title="x",
                one_line_consequence="y",
                project_id="p",
                milestone_id="m",
                context={},
            ),
            at=_at(1, 9),
        )


def test_money_decision_only_reaches_the_inbox_above_its_class_ceiling() -> None:
    inbox = DecisionInbox()
    with pytest.raises(RoutineItemRejected) as below:
        inbox.submit(
            _draft(
                kind=MONEY_DECISION,
                escalation_reason=None,
                amount=40,
                currency="EUR",
                class_ceiling=100,
            ),
            at=_at(1, 9),
        )
    assert below.value.audit_route == "audit_log"

    item = inbox.submit(
        _draft(
            kind=MONEY_DECISION,
            escalation_reason=None,
            amount=250,
            currency="EUR",
            class_ceiling=100,
        ),
        at=_at(1, 9),
    )
    assert item.amount == 250
    assert item.class_ceiling == 100
    assert inbox.pending_count() == 1


def test_escalation_requires_a_known_reason() -> None:
    inbox = DecisionInbox()
    with pytest.raises(TaxonomyRejected):
        inbox.submit(_draft(escalation_reason="vibes"), at=_at(1, 9))


# --- digest timing ----------------------------------------------------------


def test_default_schedule_is_morning_and_evening() -> None:
    schedule = default_schedule()
    assert schedule.times == (MORNING, EVENING)
    assert schedule.urgency_override_enabled is False


def test_items_accumulate_silently_until_a_scheduled_time() -> None:
    schedule = DigestSchedule(times=(MORNING, EVENING), tz=TZ, urgency_override_enabled=False)
    inbox = DecisionInbox(schedule=schedule)
    inbox.submit(_draft(), at=_at(1, 7, 30))
    assert not schedule.is_digest_time(_at(1, 7, 30))
    assert not schedule.is_digest_time(_at(1, 12))
    assert schedule.is_digest_time(_at(1, 8, 0))
    assert not schedule.is_digest_time(_at(1, 8, 1))
    assert schedule.is_digest_time(_at(1, 18, 0))

    digest = inbox.build_digest(_at(1, 8, 0))
    assert digest.badge_count == 1
    assert len(digest.items) == 1


def test_digest_includes_items_submitted_before_it_and_not_after() -> None:
    schedule = DigestSchedule(times=(MORNING, EVENING), tz=TZ, urgency_override_enabled=False)
    inbox = DecisionInbox(schedule=schedule)
    inbox.submit(_draft(title="before"), at=_at(1, 6))
    digest = inbox.build_digest(_at(1, 8, 0))
    assert [i.title for i in digest.items] == ["before"]
    inbox.submit(_draft(title="after"), at=_at(1, 9))
    digest_evening = inbox.build_digest(_at(1, 18, 0))
    assert [i.title for i in digest_evening.items] == ["before", "after"]


def test_resolved_items_leave_the_digest() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    inbox.resolve(item.decision_id, DENY, resolved_by="gert", at=_at(1, 8, 0))
    digest = inbox.build_digest(_at(1, 8, 0))
    assert digest.badge_count == 0
    assert digest.items == ()


def test_urgency_override_is_off_by_default_and_policy_gated() -> None:
    gated = DecisionInbox(
        schedule=DigestSchedule(times=(MORNING, EVENING), tz=TZ, urgency_override_enabled=False)
    )
    stop = gated.submit(
        _draft(escalation_reason=SECURITY_SENSITIVE_ACTION, urgent=True), at=_at(1, 7)
    )
    assert stop.urgent is False  # policy setting says no

    allowed = DecisionInbox(
        schedule=DigestSchedule(times=(MORNING, EVENING), tz=TZ, urgency_override_enabled=True)
    )
    urgent = allowed.submit(
        _draft(escalation_reason=SECURITY_SENSITIVE_ACTION, urgent=True), at=_at(1, 7)
    )
    assert urgent.urgent is True
    assert urgent.escalation_reason == SECURITY_SENSITIVE_ACTION

    emergency = allowed.submit(_draft(escalation_reason=EMERGENCY_STOP, urgent=True), at=_at(1, 7))
    assert emergency.urgent is True


def test_urgency_override_never_applies_to_other_reasons() -> None:
    allowed = DecisionInbox(
        schedule=DigestSchedule(times=(MORNING, EVENING), tz=TZ, urgency_override_enabled=True)
    )
    item = allowed.submit(_draft(escalation_reason=JUDGE_DOUBLE_FAIL, urgent=True), at=_at(1, 7))
    assert item.urgent is False


# --- immutable resolutions --------------------------------------------------


def test_resolution_is_immutable_and_carries_the_full_context_snapshot() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(context={"agent": "reviewer-3", "judge_run": "j-19"}), at=_at(1, 7))
    record = inbox.resolve(item.decision_id, APPROVE, resolved_by="gert", at=_at(1, 8, 30))
    assert isinstance(record, ResolutionRecord)
    assert record.resolution is APPROVE
    assert record.resolved_by == "gert"
    assert record.item_context == item.context
    assert record.item_context["judge_run"] == "j-19"
    with pytest.raises((AttributeError, TypeError)):
        record.resolution = DENY  # type: ignore[misc]


def test_resolving_twice_is_rejected() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    inbox.resolve(item.decision_id, DENY, resolved_by="gert", at=_at(1, 8))
    with pytest.raises(ItemAlreadyResolved):
        inbox.resolve(item.decision_id, APPROVE, resolved_by="gert", at=_at(1, 9))


def test_context_snapshot_is_defensively_copied_and_frozen() -> None:
    inbox = DecisionInbox()
    context: dict[str, object] = {"agent": "a", "nested": {"k": "v"}}
    item = inbox.submit(_draft(context=context), at=_at(1, 7))
    context["agent"] = "mutated"
    assert item.context["agent"] == "a"
    with pytest.raises(TypeError):
        item.context["late"] = "x"  # type: ignore[index]


def test_unknown_decision_id_is_rejected() -> None:
    inbox = DecisionInbox()
    with pytest.raises(InboxError):
        inbox.resolve("does-not-exist", APPROVE, resolved_by="gert", at=_at(1, 8))


# --- approve-as-class handoff ------------------------------------------------


def test_approve_as_class_hands_off_to_policy_classes() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(
        _draft(
            kind=POLICY_CLASS_PROPOSAL,
            escalation_reason=None,
            title="New policy class: overnight deploys",
            one_line_consequence="Creates a reusable deploy class",
            proposed_class="overnight-deploys",
        ),
        at=_at(1, 7),
    )
    record = inbox.resolve(item.decision_id, APPROVE_AS_CLASS, resolved_by="gert", at=_at(1, 8))
    handoff = record.handoff
    assert isinstance(handoff, ClassApprovalHandoff)
    assert handoff.target == "policy-classes"
    assert handoff.decision_id == item.decision_id
    assert handoff.proposed_class == "overnight-deploys"
    assert handoff.project_id == "herdr-console"
    assert handoff.milestone_id == "q4-close"


def test_approve_and_deny_do_not_produce_a_handoff() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    record = inbox.resolve(item.decision_id, DENY, resolved_by="gert", at=_at(1, 8))
    assert record.handoff is None


def test_approve_as_class_requires_a_proposed_class() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(
        _draft(kind=POLICY_CLASS_PROPOSAL, escalation_reason=None, proposed_class=None),
        at=_at(1, 7),
    )
    with pytest.raises(TaxonomyRejected):
        inbox.resolve(item.decision_id, APPROVE_AS_CLASS, resolved_by="gert", at=_at(1, 8))


# --- voice contract ----------------------------------------------------------


def test_voice_readout_has_short_title_consequence_and_options() -> None:
    inbox = DecisionInbox()
    inbox.submit(_draft(), at=_at(1, 7))
    readout = inbox.voice_readout(at=_at(1, 8, 0))
    assert isinstance(readout, VoiceReadout)
    assert readout.summary == "1 decision waiting on you"
    assert len(readout.items) == 1
    entry = readout.items[0]
    assert entry.short_title
    assert len(entry.short_title) <= 80
    assert entry.one_line_consequence
    assert entry.options == ("approve", "deny")


def test_voice_resolution_requires_show_then_confirm() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    with pytest.raises(VoiceConfirmRequired):
        inbox.resolve_by_voice(item.decision_id, APPROVE, resolved_by="gert", at=_at(1, 8))

    inbox.show_voice_confirmation(item.decision_id, APPROVE, actor="gert", at=_at(1, 8))
    record = inbox.resolve_by_voice(item.decision_id, APPROVE, resolved_by="gert", at=_at(1, 8, 5))
    assert record.resolution is APPROVE
    assert record.via_voice is True


def test_voice_confirmation_is_single_use_and_resolution_bound() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    inbox.show_voice_confirmation(item.decision_id, DENY, actor="gert", at=_at(1, 8))
    with pytest.raises(VoiceConfirmRequired):
        inbox.resolve_by_voice(
            item.decision_id, APPROVE, resolved_by="gert", at=_at(1, 8)
        )  # wrong option
    with pytest.raises(VoiceConfirmRequired):
        inbox.resolve_by_voice(
            item.decision_id, DENY, resolved_by="gert", at=_at(1, 8, 5)
        )  # already consumed
    inbox.show_voice_confirmation(item.decision_id, DENY, actor="gert", at=_at(1, 8, 6))
    record = inbox.resolve_by_voice(item.decision_id, DENY, resolved_by="gert", at=_at(1, 8, 7))
    assert record.resolution is DENY


def test_voice_confirmation_cannot_resolve_an_already_resolved_item() -> None:
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    inbox.resolve(item.decision_id, DENY, resolved_by="gert", at=_at(1, 8))
    with pytest.raises(ItemAlreadyResolved):
        inbox.show_voice_confirmation(item.decision_id, APPROVE, actor="gert", at=_at(1, 8, 1))


def test_enum_shapes() -> None:
    assert {k.value for k in ItemKind} == {
        "policy_class_proposal",
        "out_of_class",
        "escalation",
        "money_decision",
    }
    assert {r.value for r in Resolution} == {"approve", "deny", "approve_as_class"}
    assert APPROVE_AS_CLASS == Resolution.APPROVE_AS_CLASS
    assert SELF_HEALING_CAP_EXHAUSTED.value == "self_healing_cap_exhausted"
    assert EMERGENCY_STOP.value == "emergency_stop"


@pytest.mark.parametrize("actor,minute", [("other", 1), ("gert", 6)])
def test_voice_confirmation_expires_and_requires_the_same_actor(actor, minute):
    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))
    inbox.show_voice_confirmation(item.decision_id, APPROVE, actor="gert", at=_at(1, 8))
    with pytest.raises(VoiceConfirmRequired):
        inbox.resolve_by_voice(item.decision_id, APPROVE, resolved_by=actor, at=_at(1, 8, minute))
    assert inbox.pending_count() == 1


@pytest.mark.parametrize("amount,limit", [(True, 0), (1, -1), (1.5, 0)])
def test_money_requires_nonnegative_integer_minor_units(amount, limit):
    with pytest.raises(TaxonomyRejected):
        DecisionInbox().submit(
            _draft(
                kind=MONEY_DECISION,
                escalation_reason=None,
                amount=amount,
                class_ceiling=limit,
                currency="USD",
            ),
            at=_at(1, 7),
        )


def test_batch_filters_future_items_and_exposes_only_available_actions():
    inbox = DecisionInbox()
    inbox.submit(_draft(title="later"), at=_at(1, 9))
    inbox.submit(_draft(title="now", proposed_class="ship"), at=_at(1, 7))
    assert [item.title for item in inbox.build_digest(_at(1, 8)).items] == ["now"]
    assert inbox.voice_readout(at=_at(1, 8)).items[0].options == (
        "approve",
        "deny",
        "approve_as_class",
    )


def test_repeated_source_event_returns_the_same_decision_after_resolution():
    inbox = DecisionInbox()
    draft = _draft()
    original = inbox.submit(draft, at=_at(1, 7), source_ref="judge:run-1")
    record = inbox.resolve(original.decision_id, DENY, resolved_by="operator", at=_at(1, 8))
    assert record.snapshot == original
    assert inbox.submit(draft, at=_at(1, 9), source_ref="judge:run-1") == original
    assert inbox.pending_count() == 0
    with pytest.raises(InboxError):
        inbox.submit(_draft(title="different action"), at=_at(1, 9), source_ref="judge:run-1")


def test_concurrent_resolutions_produce_one_audited_decision():
    from concurrent.futures import ThreadPoolExecutor

    inbox = DecisionInbox()
    item = inbox.submit(_draft(), at=_at(1, 7))

    def submit(action):
        try:
            return inbox.resolve(item.decision_id, action, resolved_by="operator", at=_at(1, 8))
        except ItemAlreadyResolved:
            return None

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(submit, [APPROVE, DENY]))
    assert sum(r is not None for r in results) == 1


def test_disallow_non_text_context_keys_and_excessive_nesting():
    inbox = DecisionInbox()
    for bad in (
        {123: "x"},
        {"nested": {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}}},
    ):
        with pytest.raises(TaxonomyRejected):
            inbox.submit(_draft(context=bad), at=_at(1, 8))


def test_outside_schedule_only_policy_authorized_urgent_events_can_notify():
    inbox = DecisionInbox(DigestSchedule((MORNING, EVENING), TZ, True))
    inbox.submit(_draft(), at=_at(1, 7))
    assert not inbox.build_digest(_at(1, 7, 15)).items
    urgent = inbox.submit(
        _draft(escalation_reason=SECURITY_SENSITIVE_ACTION, urgent=True), at=_at(1, 7, 20)
    )
    assert inbox.build_digest(_at(1, 7, 30)).items == (urgent,)
    assert inbox.build_digest(_at(1, 8)).badge_count == 2
    assert len(inbox.voice_readout(at=_at(1, 7, 30)).items) == 2


def test_replay_rejects_boolean_substituted_for_integer_inside_context():
    inbox = DecisionInbox()
    inbox.submit(_draft(context={"prices": [1]}), at=_at(1, 7), source_ref="ref")
    with pytest.raises(InboxError):
        inbox.submit(_draft(context={"prices": [True]}), at=_at(1, 8), source_ref="ref")
