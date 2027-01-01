"""Policy classes: pure matching, rolling spend and least-scope proposals (issue #1256).

Every failure direction in this file is the same one: a class that cannot be fully verified does not execute, and the
action falls back to the operator's approval card. Nothing here executes anything and nothing here touches a store.
"""

from __future__ import annotations

import dataclasses

import pytest

from herdr_engineering.control_plane import policy_classes as pc

T0 = 1_800_000_000.0  # a fixed instant, so no test reads the wall clock
DAY = 86_400.0


# ---------------------------------------------------------------------------------------------------- classes
def make(**kw):
    base = {
        "name": "read-only-verify",
        "action_types": ("fleet.read",),
        "scope": pc.Scope(repos=("acme/*",)),
        "ceiling": pc.Ceiling(cap=25.0, currency="USD"),
        "window": pc.TimeWindow(seconds=3600.0, started_at=T0),
        "created_by": "gert",
        "created_at": T0,
        "state": pc.STATE_ACTIVE,
    }
    base.update(kw)
    return pc.PolicyClass(**base)


def request(**kw):
    base = {
        "actor": "agent-herdr-01",
        "action_type": "fleet.read",
        "target": pc.Target("repo", "acme/app"),
        "estimated_cost": 0.0,
        "at": T0,
        "project": "herdr-engineering",
    }
    base.update(kw)
    return pc.ActionRequest(**base)


def cls():
    return make()


# ---------------------------------------------------------------------------------------------------- parsing
def test_parse_stored_shape_and_refuse_unknown_keys():
    stored = [
        {
            "name": "read-only-verify",
            "action_types": ["fleet.read"],
            "scope": {"repos": ["acme/*"]},
            "spend_ceiling": 25.0,
            "window_seconds": 3600,
            "created_by": "gert",
            "created_at": T0,
        }
    ]
    parsed = pc.parse_policy_classes(stored, now=T0)
    assert len(parsed) == 1 and parsed[0].scope.repos == ("acme/*",)
    with pytest.raises(ValueError, match="policy_classes"):
        pc.parse_policy_classes([{**stored[0], "auto_execute": True}], now=T0)


def test_missing_ceiling_or_window_is_refused_never_infinite():
    """A class without a spend cap or without a time window would be an open-ended standing approval."""
    for drop in ("spend_ceiling", "window_seconds"):
        bad = [
            {
                "name": "x",
                "action_types": ["fleet.read"],
                "spend_ceiling": 5.0,
                "window_seconds": 60,
                "created_by": "gert",
                "created_at": T0,
            }
        ]
        del bad[0][drop]
        with pytest.raises(ValueError, match=drop):
            pc.parse_policy_classes(bad, now=T0)


@pytest.mark.parametrize("raw", ["x", {}, [{"name": ""}], [{"name": "x"}], "not a list"])
def test_malformed_tables_are_refused(raw):
    with pytest.raises(ValueError, match="policy_classes"):
        pc.parse_policy_classes(raw, now=T0)


def test_an_empty_table_parses_to_no_classes():
    assert list(pc.parse_policy_classes([], now=T0)) == []
    assert list(pc.parse_policy_classes(None, now=T0)) == []


@pytest.mark.parametrize("ceiling", [None, -1.0, float("nan"), float("inf"), True, "25", 1e12])
def test_nonsense_ceilings_are_refused(ceiling):
    with pytest.raises(ValueError, match="ceiling"):
        make(ceiling=pc.Ceiling(cap=ceiling, currency="USD"))


@pytest.mark.parametrize("seconds", [0, -1, 59.0, 8 * 86400.0, float("nan"), True])
def test_windows_outside_the_bound_are_refused(seconds):
    with pytest.raises(ValueError, match="window_seconds"):
        make(window=pc.TimeWindow(seconds=seconds, started_at=T0))


@pytest.mark.parametrize(
    "bad", [(), ("",), ("  ",), ("fleet.read", "fleet.read"), (1,), ("fleet.read", None)]
)
def test_a_class_needs_action_types_and_they_must_be_distinct(bad):
    with pytest.raises(ValueError, match="action_types"):
        make(action_types=bad)


def test_scope_globs_must_be_literal_and_bounded():
    for bad in (["*"], ["acme/*/*"], ["acme/app", "acme/app"], [""], ["a" * 200]):
        with pytest.raises(ValueError, match="repos"):
            pc.Scope(repos=tuple(bad))


@pytest.mark.parametrize("bad", ["Gert", "gert ", "gert@corp.example", "a" * 65, ""])
def test_created_by_is_a_plain_identity(bad):
    with pytest.raises(ValueError, match="created_by"):
        make(created_by=bad)


# ---------------------------------------------------------------------------------------------------- matching
def test_action_inside_every_field_of_the_class_matches():
    d = pc.match(cls(), request())
    assert d.matched is True and d.class_name == "read-only-verify"
    assert pc.match(
        cls(), request(action_type="fleet.read", target=pc.Target("repo", "acme/app"))
    ).matched


@pytest.mark.parametrize(
    "changed",
    [
        {"action_type": "fleet.restart"},
        {"target": pc.Target("repo", "other/app")},
        {"target": pc.Target("host", "acme/app")},
    ],
)
def test_one_field_out_of_scope_is_no_match(changed):
    d = pc.match(cls(), request(**changed))
    assert d.matched is False and d.reasons


def test_the_actor_is_not_a_scope_field_but_is_audited():
    """Who asks is recorded on every row; the class covers what is asked for, not who asks."""
    assert pc.match(cls(), request(actor="other-agent")).matched is True
    row = pc.audit_record(
        pc.evaluate([cls()], request(actor="other-agent"), at=T0, spend=charges(0.0)),
        request(actor="other-agent"),
    )
    assert row["actor"] == "other-agent"


def test_globs_match_within_a_segment_only():
    scoped = make(scope=pc.Scope(repos=("acme/*",)))
    assert pc.match(scoped, request(target=pc.Target("repo", "acme/app"))).matched is True
    assert pc.match(scoped, request(target=pc.Target("repo", "acme/app/inner"))).matched is False


def test_a_bare_wildcard_scope_is_refused():
    """ "Everything" is not a scope: a class must name what it covers."""
    with pytest.raises(ValueError, match="repos"):
        pc.Scope(repos=("*",))


def test_an_empty_scope_covers_nothing():
    assert pc.match(make(scope=pc.Scope()), request()).matched is False


def test_suspended_classes_never_match():
    d = pc.match(make(state=pc.STATE_SUSPENDED), request())
    assert d.matched is False and "suspended" in " ".join(d.reasons)


def test_revoked_classes_never_match():
    d = pc.match(make(state=pc.STATE_REVOKED), request())
    assert d.matched is False and "revoked" in " ".join(d.reasons)


def test_unknown_state_never_matches():
    with pytest.raises(ValueError, match="state"):
        make(state="archived")


def test_an_invalid_class_is_reported_not_matched():
    """A class the matcher cannot read is refused, never silently skipped over to a wider one."""
    # A class that is not a class at all is a refusal, and the matcher never raises.
    for broken in ("not a class", None, {"name": "read-only-verify"}, 7):
        d = pc.match(broken, request())
        assert d.matched is False and d.reasons[0].startswith("invalid class")
        assert d.class_name is None

    with pytest.raises(ValueError, match="scope"):
        dataclasses.replace(cls(), scope="acme/*")


def test_the_first_matching_class_wins_and_a_later_one_cannot_rescue_it():
    classes = [
        make(name="narrow", scope=pc.Scope(repos=("acme/app",))),
        make(name="wide", scope=pc.Scope(repos=("acme/*",))),
    ]
    assert pc.match_all(classes, request())[0].class_name == "narrow"
    # evaluate acts on the first class that covers the action and stops there: a refusal on the narrow one is a
    # refusal, not a reason to fall through to the wider class behind it.
    decision = pc.evaluate(
        classes, request(), at=T0, spend=charges(0.0), spend_caps={"narrow": 5.0}
    )
    assert decision.class_name == "narrow" and decision.outcome is pc.ALLOW


def test_a_class_that_covers_nothing_at_all_is_reported_as_no_class():
    d = pc.match_all([make(action_types=("ci.trigger",))], request())
    assert d[0].matched is False


def test_a_cap_absent_from_the_callers_table_blocks_the_action():
    """The enforced cap is the one the caller can prove, not the one the class carries."""
    decision = pc.evaluate(
        [cls()], request(), at=T0, spend=charges(0.0), spend_caps={"another": 100.0}
    )
    assert decision.outcome is pc.FALLBACK
    assert "spend cap" in " ".join(decision.reasons)


def test_the_callers_table_can_lower_a_class_ceiling():
    decision = pc.evaluate(
        [cls()],
        request(estimated_cost=10.0),
        spend=charges(0.0),
        at=T0,
        spend_caps={"read-only-verify": 5.0},
    )
    assert decision.outcome is pc.FALLBACK and "ceiling" in " ".join(decision.reasons)
    assert (
        pc.evaluate(
            [cls()],
            request(estimated_cost=1.0),
            spend=charges(0.0),
            at=T0,
            spend_caps={"read-only-verify": 5.0},
        ).outcome
        is pc.ALLOW
    )


# ---------------------------------------------------------------------------------------------------- time window
def test_the_window_starts_at_the_class_and_closes_after_its_length():
    window = make(window=pc.TimeWindow(seconds=3600.0, started_at=T0))
    assert pc.match(window, request(at=T0)).matched is True
    assert pc.match(window, request(at=T0 + 3600.0)).matched is False
    assert pc.match(window, request(at=T0 + DAY)).matched is False


def test_a_window_with_no_start_does_not_match():
    """A window with no start is not "in force from now"; it is unverifiable, and unverifiable means no."""
    assert pc.match(make(window=pc.TimeWindow(seconds=3600.0)), request()).matched is False


def test_a_window_rolled_forward_still_covers_its_own_length():
    """A class that never expired would be a standing approval with a start date on it."""
    window = make(window=pc.TimeWindow(seconds=3600.0, started_at=T0 + 3 * DAY))
    assert pc.match(window, request(at=T0 + 3 * DAY)).matched is True
    assert pc.match(window, request(at=T0 + 3 * DAY + 3600.0)).matched is False
    assert pc.match(window, request(at=T0)).matched is False


def test_a_window_that_has_not_started_yet_does_not_match():
    future = make(window=pc.TimeWindow(seconds=3600.0, started_at=T0 + DAY))
    assert pc.match(future, request(at=T0)).matched is False


def test_a_nonsense_instant_is_refused():
    with pytest.raises(ValueError, match="at"):
        request(at=float("nan"))
    with pytest.raises(ValueError, match="at"):
        request(at=None)


def test_a_rolled_window_keeps_its_length():
    """Rolling a window forward is not lengthening it."""
    rolled = pc.TimeWindow(seconds=3600.0, started_at=T0).rolled(T0 + DAY)
    assert rolled.seconds == 3600.0 and rolled.started_at == T0 + DAY
    with pytest.raises(ValueError, match="started_at"):
        pc.TimeWindow(seconds=3600.0, started_at=T0).rolled(None)


# ---------------------------------------------------------------------------------------------------- spend
def test_spend_accumulates_and_ignores_other_classes():
    ledger = pc.SpendLedger(cap=25.0, window_seconds=DAY)
    ledger.record("a", 4.0, at=T0)
    ledger.record("b", 90.0, at=T0)
    assert ledger.spend("a", at=T0) == 4.0
    assert ledger.spend("unknown", at=T0) == 0.0


def test_spend_rolls_out_of_the_window_and_stops_counting():
    """Only the instant being enforced against matters: a rolled window forgets what left it."""
    ledger = pc.SpendLedger(cap=25.0, window_seconds=3600.0)
    ledger.record("a", 20.0, at=T0)
    ledger.record("a", 20.0, at=T0 + 1800.0)
    assert ledger.spend("a", at=T0 + 1800.0) == 40.0
    assert ledger.spend("a", at=T0 + 3601.0) == 20.0  # the first charge left the window
    assert ledger.spend("a", at=T0 + 2 * DAY) == 0.0  # both left it


def test_spend_before_the_start_of_the_window_is_not_counted():
    ledger = pc.SpendLedger(cap=25.0, window_seconds=DAY, started_at=T0 + DAY)
    ledger.record("a", 20.0, at=T0)
    assert ledger.spend("a", at=T0 + DAY) == 0.0
    ledger.record("a", 5.0, at=T0 + DAY)
    assert ledger.spend("a", at=T0 + DAY) == 5.0


def test_a_ceiling_is_required_for_an_enforced_ledger():
    with pytest.raises(ValueError, match="cap"):
        pc.SpendLedger(cap=None)
    with pytest.raises(ValueError, match="window_seconds"):
        pc.SpendLedger(cap=10.0, window_seconds=None)


@pytest.mark.parametrize("amount", [-1.0, float("nan"), float("inf"), True, "3", pc.MAX_AMOUNT + 1])
def test_a_nonsense_amount_is_refused(amount):
    ledger = pc.SpendLedger(cap=25.0, window_seconds=DAY)
    with pytest.raises(ValueError, match="amount"):
        ledger.record("a", amount, at=T0)


def test_rolling_totals_are_capped_so_one_bad_row_cannot_blow_up_the_sum():
    ledger = pc.SpendLedger(cap=1e6, window_seconds=DAY)
    ledger.record("a", pc.MAX_AMOUNT, at=T0)
    ledger.record("a", pc.MAX_AMOUNT, at=T0)
    assert ledger.spend("a", at=T0) == pc.MAX_AMOUNT


# ---------------------------------------------------------------------------------------------------- ceiling
def test_within_ceiling_allows_a_zero_estimate():
    d = pc.evaluate([cls()], request(estimated_cost=0.0), at=T0, spend=charges(2.0))
    assert d.outcome is pc.ALLOW and d.reasons == ()


def test_an_unknown_estimate_does_not_allow():
    """No price on record is not a price of zero."""
    d = pc.evaluate([cls()], request(estimated_cost=None), at=T0, spend=charges(0.0))
    assert d.outcome is pc.FALLBACK and any("estimate" in r for r in d.reasons)


def test_a_negative_estimate_is_refused_where_the_request_is_built():
    """A negative estimate is not a discount; it is refused when the request is made."""
    with pytest.raises(ValueError, match="estimated_cost"):
        request(estimated_cost=-1.0)


def test_the_ceiling_blocks_a_repeat_that_is_alone_affordable():
    """Two 15.00 actions in one window: each fits alone, the pair does not."""
    ledger = pc.SpendLedger(cap=25.0, window_seconds=DAY)
    ledger.record("read-only-verify", 15.0, at=T0)
    decision = pc.evaluate([cls()], request(estimated_cost=15.0), spend=ledger.spend_now, at=T0)
    assert decision.outcome is pc.FALLBACK
    assert any("ceiling" in r for r in decision.reasons)


def test_the_first_action_of_a_window_needs_no_record():
    decision = pc.evaluate([cls()], request(estimated_cost=25.0), spend=charges(0.0), at=T0)
    assert decision.outcome is pc.ALLOW


def test_a_suspended_class_stops_the_next_queued_action():
    """The decision is re-made at execution time, so a suspension between queueing and running is honoured."""
    queued = cls()
    assert pc.evaluate([queued], request(), spend=charges(0.0), at=T0).outcome is pc.ALLOW
    decision = pc.evaluate(
        [dataclasses.replace(queued, state=pc.STATE_SUSPENDED)],
        request(),
        spend=charges(0.0),
        at=T0,
    )
    assert decision.outcome is pc.FALLBACK and "suspended" in " ".join(decision.reasons)


def test_a_revoked_class_stops_the_next_queued_action():
    decision = pc.evaluate(
        [dataclasses.replace(cls(), state=pc.STATE_REVOKED)], request(), spend=charges(0.0), at=T0
    )
    assert decision.outcome is pc.FALLBACK and "revoked" in " ".join(decision.reasons)


def test_no_class_at_all_falls_back_to_the_card():
    decision = pc.evaluate(
        [make(action_types=("ci.trigger",))], request(), spend=charges(0.0), at=T0
    )
    assert decision.outcome is pc.FALLBACK


def test_spend_reading_that_fails_falls_back():
    decision = pc.evaluate([cls()], request(), spend=None, at=T0)
    assert decision.outcome is pc.FALLBACK and "could not be read" in " ".join(decision.reasons)
    assert "NoneType" not in " ".join(decision.reasons)


def test_a_ceiling_that_is_not_a_positive_number_falls_back():
    d = pc.evaluate(
        [cls()], request(), at=T0, spend=charges(0.0), spend_caps={"read-only-verify": -5.0}
    )
    assert d.outcome is pc.FALLBACK


def test_a_ceiling_that_cannot_be_read_falls_back():
    """A cap that is nonsense, or missing, is not an unlimited one."""
    for caps in (
        {"read-only-verify": None},
        {"read-only-verify": -5.0},
        {"read-only-verify": float("nan")},
    ):
        d = pc.evaluate([cls()], request(), at=T0, spend=charges(0.0), spend_caps=caps)
        assert d.outcome is pc.FALLBACK


def test_decision_never_carries_an_execution():
    d = pc.evaluate([cls()], request(), at=T0, spend=charges(0.0))
    assert not any(
        f.name in ("executed", "execution_id", "performed") for f in dataclasses.fields(d)
    )
    assert d.outcome in (pc.ALLOW, pc.FALLBACK)


# ---------------------------------------------------------------------------------------------------- audit
def test_one_audit_row_per_decision_with_the_fields_that_matter():
    asked = request(target=pc.Target("repo", "acme/app"), estimated_cost=0.5)
    decision = pc.evaluate([cls()], asked, spend=charges(0.0), at=T0)
    row = pc.audit_record(decision, asked)
    assert row["class"] == "read-only-verify" and row["action"] == "fleet.read"
    assert row["target"] == "repo:acme/app" and row["actor"] == "agent-herdr-01"
    assert row["at"] == T0 and row["outcome"] == "allow" and row["cost"] == 0.5


def test_a_refusal_is_audited_too():
    asked = request(action_type="nope")
    row = pc.audit_record(pc.evaluate([cls()], asked, spend=charges(0.0), at=T0), asked)
    assert row["outcome"] == "fallback" and row["reasons"] and row["action"] == "nope"
    assert "nope" in " ".join(row["reasons"])


def test_audit_rows_are_json_serialisable():
    import json

    asked = request(target=pc.Target("service", "web"))
    rows = [
        pc.audit_record(pc.evaluate([cls()], asked, spend=charges(0.0), at=T0), asked),
        pc.audit_record(
            pc.evaluate([cls()], request(action_type="nope"), spend=charges(0.0), at=T0),
            request(action_type="nope"),
        ),
    ]
    for row in rows:
        assert json.loads(json.dumps(row)) == {
            k: (list(v) if isinstance(v, tuple) else v) for k, v in row.items()
        }


# ---------------------------------------------------------------------------------------------------- lifecycle
def test_active_can_only_suspend_or_revoke():
    assert pc.transition(cls(), pc.STATE_SUSPENDED, actor="gert", at=T0).state == pc.STATE_SUSPENDED
    assert pc.transition(cls(), pc.STATE_REVOKED, actor="gert", at=T0).state == pc.STATE_REVOKED
    with pytest.raises(ValueError, match="cannot change state"):
        pc.transition(make(state=pc.STATE_REVOKED), pc.STATE_SUSPENDED, actor="gert", at=T0)
    with pytest.raises(ValueError, match="already active"):
        pc.transition(cls(), pc.STATE_ACTIVE, actor="gert", at=T0)
    with pytest.raises(ValueError, match="proposed"):
        pc.transition(make(state=pc.STATE_PROPOSED), pc.STATE_ACTIVE, actor="gert", at=T0)


def test_suspend_and_revoke_record_who_and_when():
    suspended = pc.transition(cls(), pc.STATE_SUSPENDED, actor="gert", at=T0)
    assert suspended.suspended_by == "gert" and suspended.suspended_at == T0
    revoked = pc.transition(cls(), pc.STATE_REVOKED, actor="gert", at=T0)
    assert revoked.revoked_by == "gert" and revoked.revoked_at == T0


def test_resuming_a_suspension_keeps_the_original_start_and_ceiling():
    resumed = pc.transition(
        pc.transition(cls(), pc.STATE_SUSPENDED, actor="gert", at=T0),
        pc.STATE_ACTIVE,
        actor="gert",
        at=T0 + DAY,
    )
    assert resumed.window == make().window
    assert resumed.ceiling == make().ceiling


def test_a_lifecycle_change_with_no_actor_or_time_is_refused():
    with pytest.raises(ValueError, match="actor"):
        pc.transition(cls(), pc.STATE_SUSPENDED, actor="", at=T0)
    with pytest.raises(ValueError, match="at"):
        pc.transition(cls(), pc.STATE_SUSPENDED, actor="gert", at=None)


# ---------------------------------------------------------------------------------------------------- widening
def test_widening_is_refused_while_suspended_and_revoked():
    with pytest.raises(ValueError, match="suspend"):
        pc.widen(
            make(state=pc.STATE_SUSPENDED),
            "scope",
            ("acme/other",),
            actor="gert",
            at=T0,
            reason="asked",
        )
    with pytest.raises(ValueError, match="revoke"):
        pc.widen(
            make(state=pc.STATE_REVOKED),
            "scope",
            ("acme/other",),
            actor="gert",
            at=T0,
            reason="asked",
        )


def test_widening_needs_a_reason_and_an_operator():
    with pytest.raises(ValueError, match="reason"):
        pc.widen(cls(), "scope", ("acme/other",), actor="gert", at=T0, reason="")
    with pytest.raises(ValueError, match="actor"):
        pc.widen(cls(), "scope", ("acme/other",), actor="", at=T0, reason="operator asked")


@pytest.mark.parametrize(
    "field_,value",
    [("ceiling", 100.0), ("window", DAY * 4), ("action_types", ("fleet.read", "fleet.write"))],
)
def test_widening_a_field(field_, value):
    changed = pc.widen(cls(), field_, value, actor="gert", at=T0, reason="one more repo per week")
    assert changed.revision == 1 and changed.widened_at == T0 and changed.widened_by == "gert"
    assert changed.widen_reason == "one more repo per week"
    if field_ == "ceiling":
        assert changed.ceiling.cap == 100.0
    elif field_ == "window":
        assert changed.window.seconds == DAY * 4
    else:
        assert changed.action_types == ("fleet.read", "fleet.write")


def test_narrowing_a_field_is_refused():
    with pytest.raises(ValueError, match="narrow"):
        pc.widen(cls(), "ceiling", 1.0, actor="gert", at=T0, reason="tighten")


def test_widening_the_ceiling_keeps_the_spend_already_spent():
    """A raised ceiling must not erase the window's history, or the raise is a way past the ceiling."""
    existing = make(ceiling=pc.Ceiling(25, spent_before=7))
    changed = pc.widen(existing, "ceiling", 100.0, actor="gert", at=T0, reason="raise")
    assert changed.ceiling.spent_before == 7.0


def test_widening_an_unknown_field_is_refused():
    with pytest.raises(ValueError, match="widen"):
        pc.widen(cls(), "state", pc.STATE_SUSPENDED, actor="gert", at=T0, reason="unknown field")


def test_widening_replaces_the_class_wholesale():
    original = cls()
    changed = pc.widen(original, "ceiling", 100.0, actor="gert", at=T0, reason="raise")
    assert changed.ceiling.cap == 100.0
    assert original.ceiling.cap == 25.0  # the caller's copy is untouched


def test_a_widened_class_still_matches_and_still_reports_its_revision():
    changed = pc.widen(cls(), "ceiling", 100.0, actor="gert", at=T0, reason="raise")
    assert pc.match(changed, request()).matched is True
    assert changed.revision == 1


# ---------------------------------------------------------------------------------------------------- proposals
def test_a_one_off_approval_becomes_the_narrowest_class_that_covers_it():
    proposal = pc.propose_from_approval(
        approval={
            "id": "apr-1",
            "action_type": "fleet.read",
            "target": pc.Target("repo", "acme/app"),
            "project": "herdr-engineering",
            "cost": 1.25,
            "at": T0,
        },
        history=(),
        now=T0,
    )
    assert proposal.scope.repos == ("acme/app",) and proposal.action_types == ("fleet.read",)
    assert proposal.project == "herdr-engineering"
    assert proposal.ceiling.cap == 1.25
    assert proposal.state == pc.STATE_PROPOSED and proposal.approved is False


def approval(**kw):
    base = {
        "id": "apr-1",
        "action_type": "fleet.read",
        "target": pc.Target("host", "h1"),
        "project": "herdr-engineering",
        "cost": 1.5,
        "at": T0,
        "actor": "gert",
    }
    base.update(kw)
    return base


def test_a_proposal_is_never_an_active_class():
    proposal = pc.propose_from_approval(approval=approval(), history=(), now=T0)
    assert proposal.state == pc.STATE_PROPOSED and proposal.approved is False
    assert (
        pc.match(
            proposal, request(action_type="fleet.read", target=pc.Target("host", "h1"))
        ).matched
        is False
    )
    assert proposal.window.seconds == pc.MAX_WINDOW_SECONDS == 7 * DAY
    assert proposal.window.started_at == T0


@pytest.mark.parametrize("cost,ceiling", [(0, 1.0), (0.2, 1.0), (1.0, 1.0), (3.5, 3.5)])
def test_a_proposed_ceiling_is_at_least_one_so_a_free_action_can_become_a_class(cost, ceiling):
    proposal = pc.propose_from_approval(approval(cost=cost), history=[], now=T0)
    assert proposal.ceiling.cap == ceiling


def test_a_proposal_needs_an_estimate_to_price_its_ceiling():
    with pytest.raises(ValueError, match="cost"):
        pc.propose_from_approval(approval(cost=None), history=[], now=T0)
    with pytest.raises(ValueError, match="cost"):
        pc.propose_from_approval(approval(cost=-1.0), history=[], now=T0)


def test_an_approval_without_a_project_is_refused():
    for bad in ("", None, "Herdr"):
        with pytest.raises(ValueError, match="project"):
            pc.propose_from_approval(approval(project=bad), history=[], now=T0)


def test_a_wildcard_target_cannot_be_proposed_as_a_class():
    """A single approval for "everything" would be a standing approval by another name."""
    with pytest.raises(ValueError, match="target"):
        pc.Target("host", "acme/*")
    with pytest.raises(ValueError, match="target"):
        pc.propose_from_approval(approval(target="host:acme/*"), history=[], now=T0)


def test_a_proposal_needs_the_id_of_the_approval_it_comes_from():
    with pytest.raises(ValueError, match="approval id"):
        pc.propose_from_approval(approval(id=""), history=[], now=T0)
    proposal = pc.propose_from_approval(approval(id="apr-9"), history=[], now=T0)
    assert proposal.approval_id == "apr-9" and proposal.proposal_id == "classproposal-apr-9"


def test_repeated_approvals_of_one_target_stay_narrow():
    history = (
        {
            "id": "b",
            "action_type": "fleet.read",
            "target": pc.Target("repo", "acme/app"),
            "project": "herdr-engineering",
            "cost": 2.0,
            "at": T0 - DAY,
        },
    )
    proposal = pc.propose_from_approval(
        approval={
            "id": "a",
            "action_type": "fleet.read",
            "target": pc.Target("repo", "acme/app"),
            "project": "herdr-engineering",
            "cost": 1.0,
            "at": T0,
        },
        history=history,
        now=T0,
    )
    assert proposal.scope.repos == ("acme/app",)
    assert proposal.ceiling.cap == pytest.approx(
        2.0
    )  # the ceiling covers what was spent, not one action


def test_a_proposal_covers_only_what_was_approved_on_the_same_target():
    """A previous write must never widen a read-only proposal."""
    proposal = pc.propose_from_approval(
        approval={
            "id": "a",
            "action_type": "fleet.read",
            "target": pc.Target("repo", "acme/app"),
            "project": "herdr-engineering",
            "cost": 1.0,
            "at": T0,
        },
        history=(
            {
                "id": "b",
                "action_type": "fleet.write",
                "target": pc.Target("repo", "acme/app"),
                "project": "herdr-engineering",
                "cost": 1.0,
                "at": T0,
            },
            {
                "id": "c",
                "action_type": "fleet.write",
                "target": pc.Target("repo", "acme/other"),
                "project": "herdr-engineering",
                "cost": 1.0,
                "at": T0,
            },
            {
                "id": "d",
                "action_type": "fleet.write",
                "target": pc.Target("repo", "acme/app"),
                "project": "somewhere-else",
                "cost": 1.0,
                "at": T0,
            },
        ),
        now=T0,
    )
    assert proposal.action_types == ("fleet.read",)
    assert proposal.scope.repos == ("acme/app",)
    assert proposal.ceiling.cap == 1.0
    # The sibling repo was never approved, so nothing covers it.
    active = make(scope=proposal.scope, project=proposal.project)
    assert pc.match(active, request(target=pc.Target("repo", "acme/app"))).matched
    assert not pc.match(active, request(target=pc.Target("repo", "acme/other"))).matched


# ---------------------------------------------------------------------------------------------------- digest input
def test_digest_counts_executions_spend_and_near_ceiling():
    rows = [
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:acme/app",
            "actor": "a",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
        },
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:acme/b",
            "actor": "a",
            "outcome": "allow",
            "cost": 2.0,
            "at": T0 + 10,
            "reasons": (),
        },
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:acme/app",
            "actor": "a",
            "outcome": "fallback",
            "cost": 0.0,
            "at": T0 + 20,
            "reasons": ("no class covers fleet.read",),
        },
    ]
    digest = pc.audit_digest(
        rows,
        classes=(
            make(
                ceiling=pc.Ceiling(cap=3.0, currency="USD"),
                window=pc.TimeWindow(seconds=DAY, started_at=T0),
            ),
        ),
        now=T0 + DAY,
    )
    entry = digest["classes"][0]
    assert entry["executions"] == 2 and entry["spend"] == 3.0
    assert entry["ceiling_cap"] == 3.0
    assert entry["near_ceiling"] is True  # 3.00 of 3.00
    assert digest["anomalies"]


def test_a_first_time_target_is_an_anomaly():
    known = pc.Target("repo", "acme/app")
    rows = [
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:acme/app",
            "actor": "a",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
        }
    ]
    digest = pc.audit_digest(
        rows, seen_targets={("read-only-verify", known.as_str())}, now=T0 + DAY
    )
    assert digest["anomalies"] == []
    rows[0]["target"] = "repo:acme/new"
    digest = pc.audit_digest(
        rows, seen_targets={("read-only-verify", known.as_str())}, now=T0 + DAY
    )
    assert any("first-time target" in a for a in digest["anomalies"])


def test_failure_clusters_are_an_anomaly():
    rows = [
        {
            "class": "c",
            "action": "t",
            "target": "repo:acme/app",
            "actor": "a",
            "outcome": "fallback",
            "cost": 0.0,
            "at": T0 + i,
            "reasons": ("no class covers t",),
        }
        for i in range(pc.FAILURE_CLUSTER)
    ]
    digest = pc.audit_digest(rows, now=T0 + DAY)
    assert any("failure cluster" in a for a in digest["anomalies"])


def test_narrow_recommendations_come_from_what_the_classes_never_touched():
    digest = pc.audit_digest(
        [],
        classes=(
            make(scope=pc.Scope(repos=("acme/*",))),
            make(
                name="unused",
                action_types=("never.used",),
                scope=pc.Scope(repos=("unused/*",)),
                ceiling=pc.Ceiling(cap=1.0, currency="USD"),
                window=pc.TimeWindow(seconds=DAY, started_at=T0),
            ),
        ),
        now=T0 + DAY,
    )
    assert any(
        r["class"] == "unused" and r["direction"] == "narrow" for r in digest["recommendations"]
    )


def test_widen_recommendations_come_from_classes_sitting_on_their_ceiling():
    digest = pc.audit_digest(
        [
            {
                "class": "read-only-verify",
                "action": "fleet.read",
                "target": "repo:acme/app",
                "actor": "a",
                "outcome": "allow",
                "cost": 9.0,
                "at": T0,
                "reasons": (),
            }
        ],
        classes=(
            make(
                ceiling=pc.Ceiling(cap=10.0, currency="USD"),
                window=pc.TimeWindow(seconds=DAY, started_at=T0),
            ),
        ),
        now=T0 + DAY,
    )
    assert any(
        r["class"] == "read-only-verify" and r["direction"] == "widen"
        for r in digest["recommendations"]
    )


def test_a_digest_with_no_rows_says_so_instead_of_showing_zero_activity():
    assert pc.audit_digest([], now=T0)["classes"] == []
    assert pc.audit_digest([], now=T0)["anomalies"] == []


def test_a_malformed_row_is_refused_rather_than_counted_as_something_else():
    with pytest.raises(ValueError, match="audit row"):
        pc.audit_digest([{"class": None, "action": None}], now=T0)


def test_mixed_currency_spend_is_not_added_up():
    rows = [
        {
            "class": "a",
            "action": "t",
            "target": "repo:acme/app",
            "actor": "x",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
            "currency": "USD",
        },
        {
            "class": "a",
            "action": "t",
            "target": "repo:acme/app",
            "actor": "x",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
            "currency": "EUR",
        },
    ]
    with pytest.raises(ValueError, match="currency"):
        pc.audit_digest(rows, now=T0)


def test_classes_and_rows_without_a_project_do_not_mix():
    """One fleet's ceiling is not another fleet's ceiling."""
    rows = [
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:acme/app",
            "actor": "x",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
            "project": "a",
        },
        {
            "class": "read-only-verify",
            "action": "fleet.read",
            "target": "repo:other/app",
            "actor": "x",
            "outcome": "allow",
            "cost": 1.0,
            "at": T0,
            "reasons": (),
            "project": "b",
        },
    ]
    digest = pc.audit_digest(rows, now=T0)
    assert {c["project"] for c in digest["classes"]} == {"a", "b"}


# ---------------------------------------------------------------------------------------------------- views
def test_a_class_view_carries_its_state_and_never_a_secret():
    view = pc.class_view(cls(), spend=2.0, at=T0)
    assert view["state"] == pc.STATE_ACTIVE and view["spend"] == 2.0
    assert view["active"] is True and view["remaining"] == pytest.approx(23.0)
    assert "created_by" in view


def test_a_suspended_class_view_is_not_active_and_has_no_remaining():
    view = pc.class_view(make(state=pc.STATE_SUSPENDED), spend=2.0, at=T0)
    assert view["active"] is False and view["remaining"] is None


def charges(amount=0.0):
    ledger = pc.SpendLedger(cap=25, window_seconds=3600)
    ledger.record("read-only-verify", amount, T0)
    return ledger.spend_now


def test_missing_scope_fields_do_not_authorize_any_action():
    assert not pc.match(make(project="p"), request(project=None)).matched
    for field in ["projects", "milestones"]:
        scope = pc.Scope(repos=("acme/app",), **{field: ("restricted",)})
        assert not pc.match(make(scope=scope), request(project=None)).matched


def test_proposal_cannot_be_activated_via_suspend_and_resume():
    with pytest.raises(pc.PolicyClassError):
        pc.transition(make(state=pc.STATE_PROPOSED), pc.STATE_SUSPENDED, actor="gert", at=T0)


def test_external_spend_ceiling_cannot_widen_the_approved_one():
    d = pc.evaluate(
        [cls()],
        request(estimated_cost=30),
        at=T0,
        spend=charges(),
        spend_caps={"read-only-verify": 50},
    )
    assert not d.may_run_without_a_card


def test_expired_queued_action_is_checked_at_execution_time():
    assert pc.evaluate([cls()], request(), spend=charges(), at=T0 + DAY).outcome == pc.FALLBACK


def test_broader_class_cannot_rescue_an_exhausted_match():
    narrow = make(ceiling=pc.Ceiling(1))
    assert (
        pc.evaluate(
            [narrow, make(name="broad")], request(estimated_cost=2), at=T0, spend=charges()
        ).outcome
        == pc.FALLBACK
    )


def test_future_spend_still_counts_after_an_earlier_query():
    ledger = pc.SpendLedger(cap=25, window_seconds=3600)
    ledger.record("p", 10, T0 + 10)
    assert ledger.spend("p", T0) == 0
    assert ledger.spend("p", T0 + 30) == 10


def test_default_class_has_no_implicit_authority():
    policy = pc.PolicyClass(
        name="policy",
        action_types=("fleet.read",),
        scope=pc.Scope(repos=("acme/app",)),
        ceiling=pc.Ceiling(3),
        window=pc.TimeWindow(3600, T0),
        created_by="gert",
        created_at=T0,
    )
    assert policy.state == pc.STATE_PROPOSED
    assert not pc.evaluate([policy], request(), at=T0, spend=charges()).may_run_without_a_card


def test_view_respects_expiration_and_unstarted_window():
    assert not pc.class_view(cls(), at=T0 + DAY)["active"]
    assert (
        pc.class_view(make(window=pc.TimeWindow(3600, None)), at=T0)["window"]["closed_at"] is None
    )


def test_every_scope_is_enforced_before_a_card_can_be_suppressed():
    for name in ("a/..", "a/.", "a/\n", "bad value", "host:x"):
        with pytest.raises(pc.PolicyClassError):
            pc.Target("host", name)


def test_invalid_class_before_a_match_is_a_refusal():
    assert not pc.evaluate([{}, cls()], request(), at=T0, spend=charges()).may_run_without_a_card


def test_money_window_cannot_lose_a_charge_after_a_later_read():
    ledger = pc.SpendLedger(1, 3600)
    for v in (0.1, 0.2):
        ledger.record("read-only-verify", v, T0)
    assert ledger.spend("read-only-verify", T0 + DAY) == 0
    assert ledger.spend("read-only-verify", T0) == pc.Fraction("0.3")
    assert pc.evaluate(
        [make(ceiling=pc.Ceiling(0.3))], request(), at=T0, spend=ledger.spend_now
    ).may_run_without_a_card


def test_explicit_caps_currencies_and_window_start():
    with pytest.raises(pc.PolicyClassError):
        pc.Ceiling(pc.MAX_CEILING + 1)
    row = {
        "name": "test",
        "action_types": ["fleet.read"],
        "scope": {"repos": ["acme/app"]},
        "spend_ceiling": 30,
        "window_seconds": 3600,
        "created_by": "owner",
        "created_at": T0,
        "started_at": T0 + 10,
        "currency": "EUR",
    }
    (policy,) = pc.parse_policy_classes([row])
    assert policy.window.started_at == T0 + 10 and policy.ceiling.currency == "EUR"


def test_audit_execution_time_and_lookup_failure():
    def lookup(name, *, at, since):
        return {}[name, at]

    with pytest.raises(KeyError):
        lookup("read-only-verify", at=T0 + 60, since=T0)
    decision = pc.evaluate([cls()], request(), spend=lookup, at=T0 + 60)
    assert not decision.may_run_without_a_card
    assert pc.audit_record(decision, request())["at"] == T0 + 60


def test_shared_ceiling_aggregates_across_projects_and_recommendations_are_unique():
    rows = [
        pc.audit_record(
            pc.evaluate([cls()], request(project=p, estimated_cost=11), at=T0, spend=charges()),
            request(project=p, estimated_cost=11),
        )
        for p in ("p1", "p2")
    ]
    digest = pc.audit_digest(rows, classes=[cls()], now=T0 + 20)
    assert all(r["near_ceiling"] for r in digest["classes"])
    assert [r["direction"] for r in digest["recommendations"]] == ["widen"]


def test_refusals_separated_by_success_are_not_a_cluster():
    rows = [
        {
            "class": "c",
            "project": "p",
            "actor": "a",
            "action": "act",
            "target": "host:h",
            "cost": 0,
            "at": T0 + n,
            "outcome": "fallback" if n % 2 == 0 else "allow",
            "reasons": (),
        }
        for n in range(pc.FAILURE_CLUSTER * 2)
    ]
    assert not any("cluster" in a for a in pc.audit_digest(rows, now=T0 + 60)["anomalies"])


def test_audit_carries_the_matched_currency_and_rejects_missing_cost():
    policy = make(ceiling=pc.Ceiling(3.0, "EUR"))
    asked = request(currency="EUR", estimated_cost=1.5)
    decision = pc.evaluate([policy], asked, at=T0, spend=charges())
    assert decision.may_run_without_a_card
    entry = pc.audit_record(decision, asked)
    assert entry["currency"] == "EUR"
    assert pc.audit_digest([entry], classes=[policy], now=T0)["classes"][0]["spend"] == 1.5
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**entry, "cost": None}], now=T0)
    assert not pc.evaluate([policy], request(), at=T0, spend=charges()).may_run_without_a_card


def test_whitespace_and_new_restrictions_cannot_widen_a_class():
    with pytest.raises(pc.PolicyClassError, match="reason"):
        pc.widen(cls(), "ceiling", 50, actor="gert", at=T0, reason="       ")
    with pytest.raises(pc.PolicyClassError):
        pc.widen(cls(), "scope", {"projects": ["one"]}, actor="gert", at=T0, reason="narrow scope")
    wider = pc.widen(cls(), "scope", {"hosts": ["alpha"]}, actor="gert", at=T0, reason="add host")
    assert pc.match(wider, request()).matched


def test_loading_expired_class_with_a_clock_fails_at_the_window_boundary():
    raw = [
        {
            "name": "one",
            "action_types": ["fleet.read"],
            "scope": {"repos": ["acme/app"]},
            "spend_ceiling": 1,
            "window_seconds": 60,
            "created_by": "gert",
            "created_at": T0,
        }
    ]
    assert pc.parse_policy_classes(raw, now=T0 + 59)
    with pytest.raises(pc.PolicyClassError, match="expired"):
        pc.parse_policy_classes(raw, now=T0 + 60)


def test_malformed_explicit_currency_never_defaults_to_dollars():
    for invalid in (None, "", False):
        with pytest.raises(pc.PolicyClassError, match="currency"):
            pc.parse_policy_classes(
                [
                    {
                        "name": "one",
                        "action_types": ["fleet.read"],
                        "scope": {"repos": ["acme/app"]},
                        "created_at": T0,
                        "created_by": "operator",
                        "currency": invalid,
                        "spend_ceiling": 1,
                        "window_seconds": 600,
                    }
                ]
            )


def test_refused_action_never_sets_the_spend_currency():
    policy = make(ceiling=pc.Ceiling(20, "EUR"))
    rows = []
    for currency in ("USD", "EUR"):
        asked = request(estimated_cost=4, currency=currency)
        rows.append(pc.audit_record(pc.evaluate([policy], asked, at=T0, spend=charges()), asked))
    report = pc.audit_digest(rows, classes=[policy], now=T0 + 100)
    assert report["totals"][0]["currency"] == "EUR"
    assert report["totals"][0]["spend"] == 4
    assert report["classes"][0]["fallbacks"] == 1


def test_previous_window_cannot_trigger_a_current_widening():
    policy = cls()
    entry = pc.audit_record(
        pc.evaluate([policy], request(estimated_cost=25), at=T0, spend=charges()),
        request(estimated_cost=25),
    )
    old = {**entry, "at": T0 - 10}
    report = pc.audit_digest([old], classes=[policy], now=T0 + 50)
    assert not report["totals"][0]["near_ceiling"]
    assert report["classes"][0]["spend"] == 25
    assert not any(item["direction"] == "widen" for item in report["recommendations"])


def test_explicit_null_start_cannot_default_to_creation():
    row = {
        "name": "one",
        "action_types": ["fleet.read"],
        "scope": {"repos": ["acme/app"]},
        "spend_ceiling": 12,
        "window_seconds": 3600,
        "created_by": "gert",
        "created_at": T0,
        "state": pc.STATE_ACTIVE,
        "started_at": None,
    }
    with pytest.raises(pc.PolicyClassError, match="started_at"):
        pc.parse_policy_classes([row])


def test_proposal_rejects_uncoverable_cost():
    with pytest.raises(pc.PolicyClassError, match="ceiling"):
        pc.propose_from_approval(approval(cost=pc.MAX_CEILING + 1), history=[], now=T0)


def test_database_failure_returns_to_the_card():
    import psycopg2

    from tests.control_plane._private_pg import private_postgres

    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("requires PostgreSQL")
        conn = psycopg2.connect(dsn)
        conn.close()

        def spend(name, *, at, since):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT sum(amount) FROM approval_spend WHERE name=%s AND stamp BETWEEN %s AND %s",
                    (name, since, at),
                )
                return cur.fetchone()[0]

        assert pc.evaluate([cls()], request(), at=T0, spend=spend).outcome == pc.FALLBACK


@pytest.mark.parametrize("field", ["projects", "milestones", "repos", "hosts", "services"])
def test_explicit_null_scope_entries_are_invalid(field):
    raw = {
        "name": "one",
        "action_types": ["fleet.read"],
        "scope": {"repos": ["acme/app"], field: None},
        "spend_ceiling": 1,
        "window_seconds": 60,
        "created_by": "gert",
        "created_at": T0,
    }
    with pytest.raises(pc.PolicyClassError, match="scope"):
        pc.parse_policy_classes([raw])


def test_only_the_approved_milestone_may_affect_a_proposal():
    proposed = pc.propose_from_approval(
        approval(milestone="one"),
        history=[approval(milestone="two", cost=99), approval(milestone="one", cost=2)],
        now=T0,
    )
    assert proposed.milestone == "one" and not proposed.scope.milestones
    assert proposed.ceiling.cap == 2


def test_first_time_alert_is_unique_across_projects_for_one_target():
    rows = [
        pc.audit_record(
            pc.evaluate([cls()], request(project=p), at=T0, spend=charges()), request(project=p)
        )
        for p in ("one", "two")
    ]
    digest = pc.audit_digest(rows, classes=[cls()], now=T0)
    assert len([a for a in digest["anomalies"] if "first-time" in a]) == 1


def test_milestone_context_cannot_authorize_a_different_target_kind():
    proposal = pc.propose_from_approval(approval(milestone="one"), history=[], now=T0)
    active = make(scope=proposal.scope, project=proposal.project, milestone=proposal.milestone)
    for target, milestone, allowed in [
        (pc.Target("host", "h1"), "one", True),
        (pc.Target("host", "h1"), "other", False),
        (pc.Target("milestone", "one"), "one", False),
    ]:
        assert pc.match(active, request(target=target, milestone=milestone)).matched is allowed


def test_explicit_milestone_target_is_its_own_context():
    target = pc.Target("milestone", "one")
    proposal = pc.propose_from_approval(approval(target=target), history=[], now=T0)
    active = make(scope=proposal.scope, project=proposal.project)
    assert pc.match(active, request(target=target)).matched
    assert not pc.match(active, request(target=target, milestone="another")).matched


@pytest.mark.parametrize("kind", ["project", "milestone"])
def test_implicit_target_context_is_audited(kind):
    action = request(target=pc.Target(kind, "one"), project=None)
    decision = pc.evaluate([cls()], action, at=T0, spend=charges())
    assert pc.audit_record(decision, action)[kind] == "one"


def test_exhausted_cap_refuses_tiny_charge():
    policy = make(ceiling=pc.Ceiling(1))
    decision = pc.evaluate([policy], request(estimated_cost=1e-40), at=T0, spend=charges(1))
    assert not decision.may_run_without_a_card


def test_ledger_never_rounds_below_actual_spend():
    ledger = pc.SpendLedger(1, 3600)
    for amount in (1, 1e-40):
        ledger.record("a", amount, T0)
    assert ledger.spend("a", T0) > 1


def test_digest_accepts_inferred_project_path():
    action = request(target=pc.Target("project", "Org/Example"), project=None)
    decision = pc.evaluate([cls()], action, at=T0, spend=charges())
    pc.audit_digest([pc.audit_record(decision, action)], now=T0)


def test_digest_accepts_full_length_project_name():
    action = request(project="a" * 64)
    decision = pc.evaluate([cls()], action, at=T0, spend=charges())
    pc.audit_digest([pc.audit_record(decision, action)], now=T0)


def test_spend_reader_cannot_erase_history_on_widening():
    policy = make(ceiling=pc.Ceiling(25, spent_before=7))
    decision = pc.evaluate([policy], request(estimated_cost=19), at=T0, spend=charges(0))
    assert not decision.may_run_without_a_card


@pytest.mark.parametrize("key", pc.SCOPE_FIELDS)
def test_scope_constructor_rejects_null_fields(key):
    with pytest.raises(pc.PolicyClassError):
        pc.Scope(**{key: None})


def test_empty_widening_cannot_advance_revision():
    with pytest.raises(pc.PolicyClassError):
        pc.widen(cls(), "scope", {}, actor="gert", at=T0, reason="no change")


def test_underreported_reader_balance_blocks_even_small_charges_and_hides_headroom():
    policy = make(ceiling=pc.Ceiling(25, spent_before=7))
    decision = pc.evaluate([policy], request(estimated_cost=1), at=T0, spend=charges(6))
    assert not decision.may_run_without_a_card
    assert pc.class_view(policy, spend=6, at=T0)["remaining"] is None
    assert pc.class_view(policy, spend=7, at=T0)["remaining"] == 18


def test_widened_window_requires_spend_covering_the_entire_interval():
    policy = make(window=pc.TimeWindow(seconds=7200, started_at=T0))
    assert not pc.evaluate(
        [policy], request(estimated_cost=1), spend=charges(25), at=T0 + 4000
    ).may_run_without_a_card


def test_invalid_execution_time_sends_request_to_operator():
    assert pc.evaluate([cls()], request(), spend=charges(), at=float("nan")).outcome == pc.FALLBACK


def test_spend_does_not_include_previous_window():
    ledger = pc.SpendLedger(25, 3600)
    ledger.record("read-only-verify", 25, T0 - 1)
    assert pc.evaluate(
        [cls()], request(estimated_cost=1), at=T0, spend=ledger.spend_now
    ).may_run_without_a_card


def test_timestamp_overflow_refuses_execution():
    assert pc.evaluate([cls()], request(), spend=charges(), at=10**400).outcome == pc.FALLBACK


@pytest.mark.parametrize("reader", ["spend", "spend_now"])
def test_all_ledger_readers_require_window_coverage(reader):
    policy = make(window=pc.TimeWindow(seconds=7200, started_at=T0))
    ledger = pc.SpendLedger(25, 3600)
    ledger.record(policy.name, 25, T0)
    assert (
        pc.evaluate(
            [policy], request(estimated_cost=1), spend=getattr(ledger, reader), at=T0 + 4000
        ).outcome
        == pc.FALLBACK
    )


def test_invalid_tail_or_conflicting_revision_blocks_even_first_match():
    for tail in ({}, make(state=pc.STATE_REVOKED)):
        assert pc.evaluate([cls(), tail], request(), at=T0, spend=charges()).outcome == pc.FALLBACK


def test_displayed_headroom_can_be_spent():
    room = pc.class_view(cls(), spend=1e-40, at=T0)["remaining"]
    assert room == 24.999999999999996
    assert pc.evaluate(
        [cls()], request(estimated_cost=room), at=T0, spend=charges(1e-40)
    ).may_run_without_a_card


@pytest.mark.parametrize("invalid", [b"", bytearray(), memoryview(b""), range(0)])
def test_scope_fields_require_lists_or_tuples(invalid):
    with pytest.raises(pc.PolicyClassError):
        pc.Scope(projects=invalid, repos=("org/repo",))


def test_missing_execution_time_cannot_reuse_creation_time():
    assert pc.evaluate([cls()], request(), spend=charges(), at=None).outcome == pc.FALLBACK


def test_project_and_class_cost_use_identical_exact_arithmetic():
    rows = []
    for amount in (0.1, 0.2):
        action = request(estimated_cost=amount)
        rows.append(pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action))
    result = pc.audit_digest(rows, classes=[cls()])
    assert result["classes"][0]["spend"] == result["totals"][0]["spend"] == 0.3


@pytest.mark.parametrize("key", ["currency", "milestone", "project"])
def test_audit_derived_from_request_only(key):
    action = request()
    decision = pc.evaluate([cls()], action, at=T0, spend=charges())
    with pytest.raises(TypeError):
        pc.audit_record(decision, action, **{key: "override"})


def test_window_overflow_is_a_validation_error():
    with pytest.raises(pc.PolicyClassError):
        pc.TimeWindow(10**400, T0)


@pytest.mark.parametrize(
    "metadata",
    [
        {"revoked_at": T0},
        {"revoked_by": "operator"},
        {"suspended_at": T0},
        {"suspended_by": "operator"},
    ],
)
def test_conflicting_lifecycle_evidence_rejects_active_class(metadata):
    with pytest.raises(pc.PolicyClassError):
        make(**metadata)


def test_unrelated_request_cannot_replace_audited_action():
    decision = pc.evaluate([cls()], request(), at=T0, spend=charges())
    with pytest.raises(pc.PolicyClassError):
        pc.audit_record(decision, request(estimated_cost=5))


@pytest.mark.parametrize("name", [None, "", "bad name"])
def test_allowed_rows_require_valid_class_name(name):
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**row, "class": name}])


def test_empty_segment_does_not_match_scope():
    assert not cls().scope.covers("repo", "acme/")


@pytest.mark.parametrize("path", ["acme/.", "acme/.."])
def test_dot_segments_do_not_match_scope(path):
    assert not cls().scope.covers("repo", path)


def test_incomplete_spend_history_is_flagged_and_has_no_recommendation():
    policy = make(ceiling=pc.Ceiling(25, spent_before=24))
    report = pc.audit_digest([], classes=[policy], now=T0)
    assert report["anomalies"] and report["totals"][0]["near_ceiling"]
    assert report["recommendations"] == []


def test_future_grants_have_no_authority_or_usage_recommendations_before_effective_date():
    for policy in (
        make(created_at=T0 + 10),
        pc.widen(cls(), "ceiling", 30, actor="gert", at=T0 + 10, reason="cost increase"),
    ):
        assert pc.evaluate([policy], request(), at=T0, spend=charges()).outcome == pc.FALLBACK
        assert not pc.class_view(policy, at=T0)["active"]
        assert not pc.audit_digest([], classes=[policy], now=T0)["recommendations"]
        assert pc.evaluate([policy], request(), at=T0 + 10, spend=charges()).may_run_without_a_card


def test_backdated_grants_cannot_restore_earlier_authority():
    widened = pc.widen(cls(), "ceiling", 30, actor="gert", at=T0 + 10, reason="cost increase")
    with pytest.raises(pc.PolicyClassError):
        pc.widen(widened, "ceiling", 40, actor="gert", at=T0 + 9, reason="cost increase")
    suspended = pc.transition(widened, pc.STATE_SUSPENDED, actor="gert", at=T0 + 20)
    with pytest.raises(pc.PolicyClassError):
        pc.transition(suspended, pc.STATE_ACTIVE, actor="gert", at=T0 + 19)
    resumed = pc.transition(suspended, pc.STATE_ACTIVE, actor="gert", at=T0 + 30)
    assert not pc.match(resumed, request(at=T0 + 25)).matched
    assert pc.match(resumed, request(at=T0 + 30)).matched


def test_future_execution_cannot_affect_current_digest():
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0 + 5, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([row], now=T0)


def test_never_effective_grants_do_not_generate_recommendations():
    assert not pc.audit_digest([], classes=[make(created_at=T0 + DAY)], now=T0 + DAY)[
        "recommendations"
    ]


def test_earlier_grants_cannot_contribute_to_current_class_total():
    policy = make(created_at=T0 + 10)
    action = request(estimated_cost=24)
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    report = pc.audit_digest([row], classes=[policy], now=T0 + 20)
    assert report["totals"][0]["spend"] == 0
    assert not any(r["direction"] == "widen" for r in report["recommendations"])


def test_spend_starts_with_grant_and_survives_widening():
    policy = make(created_at=T0 + 10)
    ledger = pc.SpendLedger(25, 3600)
    ledger.record(policy.name, 25, T0)
    assert pc.evaluate(
        [policy], request(estimated_cost=10), at=T0 + 12, spend=ledger.spend_now
    ).may_run_without_a_card
    ledger.record(policy.name, 23, T0 + 14)
    policy = pc.widen(policy, "ceiling", 30, actor="gert", at=T0 + 20, reason="higher cost")
    assert not pc.evaluate(
        [policy], request(estimated_cost=10), at=T0 + 21, spend=ledger.spend_now
    ).may_run_without_a_card


def test_proposals_ignore_future_costs_and_refuse_future_approval():
    future = approval(cost=99, at=T0 + 10)
    assert pc.propose_from_approval(approval(), history=[future], now=T0).ceiling.cap == 1.5
    with pytest.raises(pc.PolicyClassError):
        pc.propose_from_approval(future, history=[], now=T0)


@pytest.mark.parametrize("kind", ["project", "milestone"])
def test_allowed_digest_rows_require_consistent_scope(kind):
    action = request(target=pc.Target(kind, "one"), project="one")
    policy = make(scope=pc.Scope(**{kind + "s": ("one",)}))
    row = pc.audit_record(pc.evaluate([policy], action, at=T0, spend=charges()), action)
    assert row["outcome"] == pc.ALLOW
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**row, kind: "other"}])
    row.pop(kind)
    assert pc.audit_digest([row])["classes"][0]["project"] == "one"


def test_unknown_spend_has_no_verified_headroom():
    assert pc.class_view(cls(), at=T0)["remaining"] is None
    assert pc.class_view(cls(), at=T0, spend=0)["remaining"] == 25


@pytest.mark.parametrize("explicit", [True, False])
def test_proposal_prices_equivalent_milestone_context(explicit):
    target = pc.Target("milestone", "one")
    current = approval(target=target, milestone="one" if explicit else None)
    prior = approval(target=target, milestone=None if explicit else "one", cost=9)
    assert pc.propose_from_approval(current, history=[prior], now=T0).ceiling.cap == 9


@pytest.mark.parametrize(
    "changes",
    [
        {"project": "other"},
        {"milestone": "other"},
        {"target": "repo:other/app"},
        {"action": "fleet.write"},
    ],
)
def test_current_usage_rejects_conflicts_with_granted_authority(changes):
    policy = make(project="one", milestone="two")
    action = request(project="one", milestone="two")
    row = pc.audit_record(pc.evaluate([policy], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**row, **changes}], classes=[policy])


def test_invalid_actor_cannot_become_operator():
    with pytest.raises(pc.PolicyClassError):
        pc.propose_from_approval(approval(actor=""), history=[], now=T0)


@pytest.mark.parametrize("key", ["project", "milestone"])
@pytest.mark.parametrize("invalid", ["..", "a/b", "", [], False])
def test_digest_context_has_the_same_validation_as_the_request(key, invalid):
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**row, key: invalid}])


def test_recreated_class_does_not_mix_prior_currency_with_current_utilization():
    current = make(ceiling=pc.Ceiling(25, "EUR"))
    action = request(currency="EUR", estimated_cost=5)
    row = pc.audit_record(pc.evaluate([current], action, at=T0, spend=charges()), action)
    past = {**row, "currency": "USD", "at": T0 - 1, "cost": 24}
    result = pc.audit_digest([past, row], classes=[current], now=T0 + 1)
    assert {r["currency"]: r["spend"] for r in result["classes"]} == {"USD": 24, "EUR": 5}
    assert result["totals"][0]["spend"] == 5
    with pytest.raises(pc.PolicyClassError):
        pc.audit_digest([{**past, "at": T0}], classes=[current])


@pytest.mark.parametrize("costs", [(26,), (16, 10), (25, 1e-40)])
def test_over_budget_is_an_anomaly_never_a_recommendation(costs):
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    report = pc.audit_digest(
        [{**row, "cost": cost} for cost in costs], classes=[cls()], now=T0 + 60
    )
    assert report["recommendations"] == []
    assert any("exceeded" in reason for reason in report["anomalies"])


def test_unconfigured_history_groups_refusals_with_executions_without_adding_cost():
    action = request(estimated_cost=4)
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    [summary] = pc.audit_digest([{**row, "outcome": "fallback"}, row])["classes"]
    assert summary["fallbacks"] == 1 and summary["spend"] == 4


@pytest.mark.parametrize("state", [pc.STATE_REVOKED, pc.STATE_SUSPENDED])
def test_digest_refuses_execution_from_immediate_stop_boundary(state):
    policy = cls()
    action = request(estimated_cost=4)
    row = pc.audit_record(pc.evaluate([policy], action, at=T0, spend=charges()), action)
    stopped = pc.transition(policy, state, actor="operator", at=T0 + 1)
    assert pc.audit_digest([row], classes=[stopped], now=T0 + 2)["totals"][0]["spend"] == 4
    for at in (T0 + 1, T0 + 2):
        with pytest.raises(pc.PolicyClassError, match="inactive"):
            pc.audit_digest([row, {**row, "at": at}], classes=[stopped], now=T0 + 2)


def test_digest_rejects_proposals_and_all_prior_suspension_intervals():
    policy = cls()
    action = request(estimated_cost=4)
    row = pc.audit_record(pc.evaluate([policy], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError, match="inactive"):
        pc.audit_digest([row], classes=[make(state=pc.STATE_PROPOSED)])
    for start in (1, 5):
        policy = pc.transition(policy, pc.STATE_SUSPENDED, actor="operator", at=T0 + start)
        policy = pc.transition(policy, pc.STATE_ACTIVE, actor="operator", at=T0 + start + 2)
    for when in (1, 2, 5, 6):
        with pytest.raises(pc.PolicyClassError, match="inactive"):
            pc.audit_digest([{**row, "at": T0 + when}], classes=[policy], now=T0 + 8)
    valid = [{**row, "at": T0 + when} for when in (0, 3, 7)]
    assert pc.audit_digest(valid, classes=[policy], now=T0 + 8)["totals"][0]["spend"] == 12


def test_nonretroactive_permissions_and_revoked_proposals():
    policy = cls()
    action = request(estimated_cost=2)
    row = pc.audit_record(pc.evaluate([policy], action, at=T0, spend=charges()), action)
    rejected = pc.transition(
        make(state=pc.STATE_PROPOSED), pc.STATE_REVOKED, actor="operator", at=T0 + 10
    )
    with pytest.raises(pc.PolicyClassError, match="inactive"):
        pc.audit_digest([row], classes=[rejected])
    policy = pc.widen(
        policy,
        "action_types",
        ["fleet.write"],
        actor="operator",
        at=T0 + 10,
        reason="allow updates",
    )
    policy = pc.widen(policy, "ceiling", 50, actor="operator", at=T0 + 20, reason="more budget")
    write = request(action_type="fleet.write", at=T0 + 10, estimated_cost=2)
    second = pc.audit_record(pc.evaluate([policy], write, at=T0 + 20, spend=charges()), write)
    with pytest.raises(pc.PolicyClassError, match="scope"):
        pc.audit_digest([{**second, "at": T0 + 9}], classes=[policy])
    result = pc.audit_digest([row, {**second, "at": T0 + 10}], classes=[policy])
    assert result["totals"][0]["spend"] == 4
    result = pc.audit_digest([{**row, "cost": 26}], classes=[policy])
    assert any("exceeded" in value for value in result["anomalies"])


def test_digest_rejects_post_creation_execution_outside_grant_window():
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError, match="window"):
        pc.audit_digest([{**row, "at": T0 + 3600}], classes=[cls()])


@pytest.mark.parametrize(
    "metadata", [{"widened_at": T0}, {"widened_by": "operator"}, {"widen_reason": "new action"}]
)
def test_widening_metadata_requires_revision_history(metadata):
    with pytest.raises(pc.PolicyClassError, match="widening"):
        make(**metadata)


@pytest.mark.parametrize("state", [pc.STATE_SUSPENDED, pc.STATE_REVOKED])
def test_digest_cannot_assume_missing_stop_time(state):
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError, match="inactive"):
        pc.audit_digest([row], classes=[make(state=state)])


def test_paged_audit_combines_charges_before_recommending_changes():
    action = request(estimated_cost=15)
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    first = [row] + [{**row, "cost": 0}] * (pc.MAX_DIGEST_ROWS - 1)
    report = pc.audit_digest_pages(iter([first, [{**row, "at": T0 + 1}]]), classes=[cls()])
    assert report["rows"] == pc.MAX_DIGEST_ROWS + 1
    assert report["totals"][0]["spend"] == 30 and report["recommendations"] == []
    assert any("exceeded" in reason for reason in report["anomalies"])
    with pytest.raises(pc.PolicyClassError, match="order"):
        pc.audit_digest_pages([[{**row, "at": T0 + 1}], [row]])


def test_unknown_suspension_start_cannot_be_lost_on_revocation():
    policy = make(state=pc.STATE_SUSPENDED)
    revoked = pc.transition(policy, pc.STATE_REVOKED, actor="operator", at=T0 + 10)
    action = request()
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    with pytest.raises(pc.PolicyClassError, match="inactive"):
        pc.audit_digest([row], classes=[revoked])


def test_later_charges_never_fill_a_hole_in_retained_spend():
    policy = make(ceiling=pc.Ceiling(25, spent_before=20))
    policy = pc.widen(
        policy, "ceiling", 40, actor="operator", at=T0 + 5, reason="room for more work"
    )
    policy = pc.widen(
        policy, "action_types", ["fleet.write"], actor="operator", at=T0 + 9, reason="allow updates"
    )
    action = request(estimated_cost=1)
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    report = pc.audit_digest(
        [{**row, "cost": 8}, {**row, "cost": 25, "at": T0 + 5}], classes=[policy], now=T0 + 10
    )
    assert report["totals"][0]["spend"] == 45
    assert any("retained" in a for a in report["anomalies"])
    assert any("exceeded" in a for a in report["anomalies"])
    assert not report["recommendations"]


def test_repeated_ceiling_increase_does_not_move_retained_charges():
    policy = make(ceiling=pc.Ceiling(25, spent_before=20))
    policy = pc.widen(policy, "ceiling", 40, actor="operator", at=T0 + 5, reason="first increase")
    policy = pc.widen(policy, "ceiling", 50, actor="operator", at=T0 + 9, reason="second increase")
    action = request(estimated_cost=1, at=T0 + 10)
    ledger = pc.SpendLedger(cap=50, window_seconds=3600)
    ledger.record(policy.name, 20, T0 + 5)
    assert not pc.evaluate(
        [policy], action, at=T0 + 10, spend=ledger.spend_now
    ).may_run_without_a_card
    earlier = request(estimated_cost=20)
    row = pc.audit_record(pc.evaluate([cls()], earlier, at=T0, spend=charges()), earlier)
    report = pc.audit_digest([{**row, "at": T0 + 5}], classes=[policy], now=T0 + 10)
    assert report["totals"][0]["spend"] == 40
    ledger.record(policy.name, 20, T0 + 4)
    assert pc.evaluate([policy], action, at=T0 + 10, spend=ledger.spend_now).may_run_without_a_card


def test_opening_balance_is_a_floor_until_first_increase():
    policy = make(ceiling=pc.Ceiling(25, spent_before=7))
    action = request(estimated_cost=7)
    decision = pc.evaluate([policy], action, at=T0, spend=charges(7))
    assert decision.may_run_without_a_card
    report = pc.audit_digest([pc.audit_record(decision, action)], classes=[policy])
    assert report["totals"][0]["spend"] == 7
    assert not any("retained" in a for a in report["anomalies"])
    wider = pc.widen(policy, "ceiling", 40, actor="operator", at=T0 + 1, reason="extra spend")
    assert pc.class_view(wider, spend=7, at=T0 + 2)["remaining"] is None
    assert pc.class_view(wider, spend=7, retained_subtotal=7, at=T0 + 2)["remaining"] == 33
    assert pc.class_view(wider, spend=7, retained_subtotal=8, at=T0 + 2)["remaining"] is None


def test_retained_proof_never_uses_upward_rounding():
    retained = 1.0000000000000002
    policy = make(ceiling=pc.Ceiling(2, spent_before=retained))
    ledger = pc.SpendLedger(2, 3600)
    for amount in (1, 1e-40):
        ledger.record(policy.name, amount, T0)
    assert ledger.spend(policy.name, T0) == 1 + pc.Fraction("1e-40") < pc.Fraction(str(retained))
    assert not pc.evaluate(
        [policy], request(), at=T0, spend=ledger.spend_now
    ).may_run_without_a_card
    wider = pc.widen(policy, "ceiling", 3, actor="operator", at=T0 + 1, reason="more work")
    assert not pc.evaluate(
        [wider], request(), at=T0 + 2, spend=ledger.spend_now
    ).may_run_without_a_card


@pytest.mark.parametrize("context", ["project", "milestone"])
def test_repeating_explicit_context_when_adding_repository_is_not_narrowing(context):
    policy = make(**{context: "fixed"})
    wider = pc.widen(
        policy,
        "scope",
        {context + "s": ["fixed"], "repos": ["new/*"]},
        actor="operator",
        at=T0 + 1,
        reason="new repository",
    )
    assert wider.scope.covers("repo", "new/app")
    with pytest.raises(pc.PolicyClassError):
        pc.widen(
            policy,
            "scope",
            {context + "s": ["other"], "repos": ["new/*"]},
            actor="operator",
            at=T0 + 1,
            reason="changed context",
        )


def test_both_ledger_readers_and_view_agree_on_sub_float_retained_gap():
    policy = make(ceiling=pc.Ceiling(2, spent_before=1.0000000000000002))
    ledger = pc.SpendLedger(2, 3600)
    for amount in (1, 1e-40):
        ledger.record(policy.name, amount, T0)
    for reader in (ledger.spend, ledger.spend_now):
        assert not pc.evaluate([policy], request(), at=T0, spend=reader).may_run_without_a_card
        view = pc.class_view(policy, spend=reader(policy.name, at=T0, since=T0), at=T0)
        assert view["remaining"] is None


@pytest.mark.parametrize("field", ["projects", "milestones"])
def test_widen_empty_scope_to_first_context(field):
    policy = make(scope=pc.Scope())
    changed = pc.widen(
        policy, "scope", {field: ["first"]}, actor="operator", at=T0, reason="enable first target"
    )
    assert changed.scope.covers(field[:-1], "first")


def test_widen_counts_distinct_targets_at_limit():
    original = tuple(f"org/app{i}" for i in range(pc.MAX_ENTRIES - 1))
    changed = pc.widen(
        make(scope=pc.Scope(repos=original)),
        "scope",
        {"repos": [original[0], "org/new"]},
        actor="operator",
        at=T0,
        reason="last target",
    )
    assert changed.scope.repos == (*original, "org/new")


def test_mixed_scope_widening_accepts_unchanged_fields():
    result = pc.widen(
        cls(),
        "scope",
        {"repos": ["acme/*"], "hosts": ["worker"]},
        actor="operator",
        at=T0 + 1,
        reason="add worker",
    )
    assert result.scope.repos == ("acme/*",) and result.scope.hosts == ("worker",)


def test_historical_overrun_accounts_for_unreported_retained_spend():
    policy = make(ceiling=pc.Ceiling(25, spent_before=20))
    policy = pc.widen(policy, "ceiling", 30, actor="operator", at=T0 + 5, reason="raise once")
    policy = pc.widen(policy, "ceiling", 60, actor="operator", at=T0 + 10, reason="raise twice")
    action = request(estimated_cost=15)
    row = pc.audit_record(pc.evaluate([cls()], action, at=T0, spend=charges()), action)
    report = pc.audit_digest([{**row, "at": T0 + 7}], classes=[policy], now=T0 + 12)
    assert any("exceeded" in a for a in report["anomalies"])


@pytest.mark.parametrize("field", pc.SCOPE_FIELDS)
def test_widen_rejects_null_fields_even_when_another_field_adds_scope(field):
    extra = "hosts" if field == "repos" else "repos"
    with pytest.raises(pc.PolicyClassError, match="null"):
        pc.widen(
            cls(),
            "scope",
            {field: None, extra: ["fresh"]},
            actor="operator",
            at=T0 + 1,
            reason="invalid change",
        )


def test_empty_ledger_cannot_attest_to_uncovered_or_unanchored_history():
    ledger = pc.SpendLedger(25, 3600, started_at=T0 + 10)
    for since in (T0, float("nan"), True, T0 + 11):
        with pytest.raises(pc.PolicyClassError):
            ledger.spend("empty", since=since)
    with pytest.raises(pc.PolicyClassError):
        ledger.spend("empty", at=T0)
    assert ledger.spend("empty", at=T0 + 11, since=T0 + 10) == 0


def test_an_already_covered_literal_cannot_advance_scope_revision():
    with pytest.raises(pc.PolicyClassError, match="add scope"):
        pc.widen(
            cls(),
            "scope",
            {"repos": ["acme/app"]},
            actor="operator",
            at=T0,
            reason="already covered",
        )


@pytest.mark.parametrize("field", ["project", "milestone"])
def test_widen_preserves_fixed_effective_context(field):
    policy = make(**{field: "fixed"}, scope=pc.Scope(**{field + "s": ("fixed",)}))
    with pytest.raises(pc.PolicyClassError, match="add scope"):
        pc.widen(
            policy, "scope", {field + "s": ["other"]}, actor="operator", at=T0, reason="no effect"
        )


@pytest.mark.parametrize("missing", ["at", "since"])
def test_execution_reader_requires_explicit_endpoints(missing):
    ledger = pc.SpendLedger(2, 3600)
    ledger.record("policy", 1, T0)
    with pytest.raises(pc.PolicyClassError):
        ledger.spend_now("policy", **{"at": T0, "since": T0, missing: None})


def test_only_direct_targets_can_supply_path_context():
    direct = make(scope=pc.Scope(projects=("Org/*",)))
    with pytest.raises(pc.PolicyClassError, match="add scope"):
        pc.widen(
            direct,
            "scope",
            {"hosts": ["worker"]},
            actor="operator",
            at=T0,
            reason="no possible caller",
        )
    wider = pc.widen(
        direct, "scope", {"projects": ["More/*"]}, actor="operator", at=T0, reason="direct target"
    )
    assert wider.scope.covers("project", "More/project")


def test_first_effective_grant_can_reconcile_conflicting_contexts():
    policy = make(scope=pc.Scope(projects=("other",)), project="fixed")
    wider = pc.widen(
        policy,
        "scope",
        {"projects": ["fixed"], "milestones": ["release"]},
        actor="operator",
        at=T0,
        reason="resolve scope",
    )
    assert pc.match(
        wider, request(target=pc.Target("project", "fixed"), project="fixed", milestone="release")
    ).matched
    impossible = make(scope=pc.Scope(projects=("Org/*",), milestones=("Team/*",)))
    with pytest.raises(pc.PolicyClassError, match="add scope"):
        pc.widen(
            impossible,
            "scope",
            {"projects": ["More/*"]},
            actor="operator",
            at=T0,
            reason="still impossible",
        )


def test_maximum_length_wildcard_must_cover_a_new_concrete_target():
    import string

    prefix = "/".join(["a" * 63] * 3 + ["b" * 61]) + "/"
    assert len(prefix) == 254
    names = tuple(prefix + c for c in string.ascii_letters + string.digits + "_-")
    with pytest.raises(pc.PolicyClassError, match="add scope"):
        pc.widen(
            make(scope=pc.Scope(repos=names)),
            "scope",
            {"repos": [prefix + "*"]},
            actor="operator",
            at=T0,
            reason="already complete",
        )
    wider = pc.widen(
        make(scope=pc.Scope(repos=names[:-1])),
        "scope",
        {"repos": [prefix + "*"]},
        actor="operator",
        at=T0,
        reason="one valid name missing",
    )
    assert wider.scope.covers("repo", names[-1])
