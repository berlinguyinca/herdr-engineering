"""Project/milestone/session rollup logic for the big-picture console API (issue #1259).

Pure typed records: no storage, no HTTP, no mocks. Every datetime is explicit UTC.
"""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone

import pytest

from herdr_engineering.control_plane import project_timeline as pt

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def project(**kw):
    base = {
        "project_id": "herdr-platform",
        "tenant_id": "dev-fleet",
        "name": "Herdr platform",
        "target_date": NOW + 30 * DAY,
        "status_override": None,
        "budget": 100.0,
    }
    base.update(kw)
    return pt.Project(**base)


def milestone(mid, project_id="herdr-platform", **kw):
    base = {
        "tenant_id": "dev-fleet",
        "project_id": project_id,
        "milestone_id": mid,
        "title": f"milestone {mid}",
        "due_at": NOW + 7 * DAY,
        "state": pt.MilestoneState.OPEN,
    }
    base.update(kw)
    return pt.Milestone(**base)


def session(sid, project_id="herdr-platform", milestone_id="m1", **kw):
    base = {
        "tenant_id": "dev-fleet",
        "project_id": project_id,
        "milestone_id": milestone_id,
        "session_id": sid,
        "state": pt.SessionState.ACTIVE,
        "spend": 1.0,
        "judge_failed": False,
        "last_event_at": NOW - DAY,
    }
    base.update(kw)
    return pt.Session(**base)


def rollup(**kw):
    base = {"project": project(), "milestones": (), "sessions": (), "now": NOW}
    base.update(kw)
    return pt.rollup_project(**base)


# ---- records are immutable and typed -------------------------------------------------


def test_records_are_frozen():
    p = project()
    with pytest.raises(FrozenInstanceError):
        p.name = "other"  # type: ignore[misc]
    m = milestone("m1")
    with pytest.raises(FrozenInstanceError):
        m.due_at = NOW  # type: ignore[misc]
    s = session("s1")
    with pytest.raises(FrozenInstanceError):
        s.spend = 2.0  # type: ignore[misc]


def test_record_rejects_naive_or_missing_datetimes():
    with pytest.raises(pt.TimelineError):
        milestone("m1", due_at=NOW.replace(tzinfo=None))
    with pytest.raises(pt.TimelineError):
        project(target_date=NOW.replace(tzinfo=None))


def test_record_rejects_bad_ids_and_states():
    with pytest.raises(pt.TimelineError):
        project(project_id="")
    with pytest.raises(pt.TimelineError):
        project(tenant_id="")
    with pytest.raises(pt.TimelineError):
        milestone("m1", state="open")  # raw strings, not the enum
    with pytest.raises(pt.TimelineError):
        session("s1", state="running")
    with pytest.raises(pt.TimelineError):
        session("s1", spend=-1.0)
    with pytest.raises(pt.TimelineError):
        project(budget=-5.0)


def test_non_utc_offsets_are_normalised_to_utc():
    plus2 = datetime(2026, 12, 30, 11, 0, tzinfo=timezone(timedelta(hours=2)))
    m = milestone("m1", due_at=plus2)
    assert m.due_at.tzinfo is UTC
    assert m.due_at == datetime(2026, 12, 30, 9, 0, tzinfo=UTC)


# ---- rollup derivation ---------------------------------------------------------------


def test_rollup_on_track_when_nothing_is_wrong():
    r = rollup(milestones=(milestone("m1"),), sessions=(session("s1"),))
    assert r.status is pt.ProjectStatus.ON_TRACK
    assert r.active_sessions == 1
    assert r.blocked_session_ids == ()
    assert r.overdue_milestone_ids == ()
    assert r.spend == pytest.approx(1.0)
    assert r.over_budget is False
    assert r.last_event_at == NOW - DAY


def test_rollup_blocked_by_blocked_session_and_blocked_wins():
    r = rollup(
        milestones=(milestone("m1", due_at=NOW - DAY),),  # overdue too
        sessions=(
            session("s1", state=pt.SessionState.BLOCKED),
            session("s2", state=pt.SessionState.BLOCKED),
        ),
    )
    assert r.status is pt.ProjectStatus.BLOCKED
    assert r.blocked_session_ids == ("s1", "s2")  # deterministic order
    assert r.active_sessions == 0


def test_rollup_at_risk_from_overdue_open_milestone():
    r = rollup(
        milestones=(
            milestone("m-done", due_at=NOW - 2 * DAY, state=pt.MilestoneState.DONE),
            milestone("m-late", due_at=NOW - DAY),
            milestone("m-future"),
        )
    )
    assert r.status is pt.ProjectStatus.AT_RISK
    assert r.overdue_milestone_ids == ("m-late",)  # done milestones are never overdue


def test_rollup_at_risk_from_judge_failure():
    r = rollup(sessions=(session("s1", judge_failed=True),))
    assert r.status is pt.ProjectStatus.AT_RISK
    assert r.judge_failed_session_ids == ("s1",)


def test_rollup_status_override_wins_but_only_among_valid_values():
    r = rollup(
        project=project(status_override=pt.ProjectStatus.BLOCKED),
        milestones=(milestone("m1"),),
        sessions=(session("s1"),),
    )
    assert r.status is pt.ProjectStatus.BLOCKED
    with pytest.raises(pt.TimelineError):
        project(status_override="on_track")


def test_rollup_spend_and_budget():
    r = rollup(
        project=project(budget=3.0),
        sessions=(session("s1", spend=2.0), session("s2", spend=1.5)),
    )
    assert r.spend == pytest.approx(3.5)
    assert r.budget == pytest.approx(3.0)
    assert r.over_budget is True
    r2 = rollup(project=project(budget=None), sessions=(session("s1"),))
    assert r2.over_budget is None  # no limit has been configured


def test_rollup_last_event_is_the_latest_session_event():
    r = rollup(
        sessions=(
            session("s1", last_event_at=NOW - 3 * DAY),
            session("s2", last_event_at=NOW - timedelta(hours=2)),
            session("s3", last_event_at=None),
        )
    )
    assert r.last_event_at == NOW - timedelta(hours=2)


def test_rollup_accepts_explicit_clock_callable():
    r = pt.rollup_project(
        project=project(),
        milestones=(milestone("m-late", due_at=NOW - DAY),),
        sessions=(),
        now=lambda: NOW,
    )
    assert r.status is pt.ProjectStatus.AT_RISK
    with pytest.raises(pt.TimelineError):
        pt.rollup_project(
            project=project(), milestones=(), sessions=(), now=lambda: NOW.replace(tzinfo=None)
        )


# ---- timeline window ----------------------------------------------------------------


def test_timeline_window_is_half_open_start_inclusive_end_exclusive():
    start, end = NOW, NOW + 7 * DAY
    ms = (
        milestone("m-start", due_at=start),  # in
        milestone("m-end", due_at=end),  # out
        milestone("m-inside", due_at=start + DAY),  # in
    )
    entries = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, now=NOW
    )
    ids = [e.milestone_id for e in entries]
    assert "m-start" in ids and "m-inside" in ids and "m-end" not in ids


def test_timeline_rejects_inverted_or_empty_window():
    with pytest.raises(pt.TimelineError):
        pt.timeline(
            project(), (), (), start=NOW + DAY, end=NOW, granularity=pt.Granularity.WEEK, now=NOW
        )
    with pytest.raises(pt.TimelineError):
        pt.timeline(project(), (), (), start=NOW, end=NOW, granularity=pt.Granularity.WEEK, now=NOW)


def test_timeline_overdue_and_at_risk_first_then_by_due_date():
    start = NOW - 30 * DAY
    end = NOW + 30 * DAY
    ms = (
        milestone("m-ok", due_at=NOW + 5 * DAY),
        milestone("m-overdue", due_at=NOW - 2 * DAY),
        milestone("m-due-today", due_at=NOW),
    )
    entries = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, now=NOW
    )
    ids = [e.milestone_id for e in entries]
    assert ids[0] == "m-overdue" and ids[0].startswith("m-over")
    assert ids[-1] == "m-ok"
    assert all(e.overdue for e in entries[:1])


def test_timeline_orders_overdue_group_deterministically():
    start, end = NOW - 30 * DAY, NOW + 30 * DAY
    ms = (
        milestone("m-b", due_at=NOW - DAY),
        milestone("m-a", due_at=NOW - 5 * DAY),
    )
    entries = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, now=NOW
    )
    assert [e.milestone_id for e in entries] == ["m-a", "m-b"]  # earliest due first


def test_timeline_ties_break_on_project_then_milestone_id():
    start, end = NOW - DAY, NOW + DAY
    ms = (
        milestone("m-z", project_id="bbb", due_at=NOW),
        milestone("m-a", project_id="bbb", due_at=NOW),
        milestone("m-a2", project_id="aaa", due_at=NOW),
    )
    entries = pt.portfolio_timeline(
        (project(project_id="bbb"), project(project_id="aaa")),
        ms,
        (),
        start=start,
        end=end,
        granularity=pt.Granularity.WEEK,
        tenant_id="dev-fleet",
        now=NOW,
    )
    assert [e.milestone_id for e in entries] == ["m-a2", "m-a", "m-z"]


def test_timeline_done_milestones_are_kept_but_not_marked_overdue():
    start, end = NOW - 10 * DAY, NOW + 10 * DAY
    ms = (milestone("m-done", due_at=NOW - 5 * DAY, state=pt.MilestoneState.DONE),)
    entries = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, now=NOW
    )
    assert len(entries) == 1
    assert entries[0].overdue is False


def test_timeline_week_and_month_buckets():
    start, end = NOW - DAY, NOW + 40 * DAY
    ms = (milestone("m1", due_at=NOW + 2 * DAY), milestone("m2", due_at=NOW + 35 * DAY))
    week = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, now=NOW
    )
    month = pt.timeline(
        project(), ms, (), start=start, end=end, granularity=pt.Granularity.MONTH, now=NOW
    )
    # Week bucket: Monday of the ISO week containing the due date.
    assert week[0].bucket == datetime(2026, 12, 28, tzinfo=UTC)  # Mon before NOW
    # Month bucket: first of the month.
    assert month[1].bucket == datetime(2027, 2, 1, tzinfo=UTC)
    with pytest.raises(pt.TimelineError):
        pt.timeline(project(), ms, (), start=start, end=end, granularity="week", now=NOW)


# ---- tenant filtering ----------------------------------------------------------------


def test_timeline_filters_projects_by_tenant():
    start, end = NOW - DAY, NOW + 30 * DAY
    p_ours = project(project_id="p-ours", tenant_id="dev-fleet")
    p_theirs = project(project_id="p-ours", tenant_id="other")
    ms = (
        milestone("m-ours", project_id="p-ours"),
        milestone("m-theirs", project_id=p_theirs.project_id, tenant_id=p_theirs.tenant_id),
    )
    entries = pt.timeline(
        p_ours,
        ms,
        (),
        start=start,
        end=end,
        granularity=pt.Granularity.WEEK,
        tenant_id="dev-fleet",
        now=NOW,
    )
    assert [e.milestone_id for e in entries] == ["m-ours"]


def test_timeline_without_tenant_id_returns_only_the_projects_own_tenant():
    # A single project query is always scoped to the project's tenant; a second
    # tenant's milestone can never leak in even if it shares the project id shape.
    start, end = NOW - DAY, NOW + 30 * DAY
    p = project(project_id="aims-proj", tenant_id="aims")
    ms = (milestone("m-aims", project_id="aims-proj", tenant_id="aims"),)
    entries = pt.timeline(
        p, ms, (), start=start, end=end, granularity=pt.Granularity.WEEK, tenant_id="aims", now=NOW
    )
    assert [e.milestone_id for e in entries] == ["m-aims"]
    with pytest.raises(pt.TimelineError):
        pt.timeline(
            p,
            ms,
            (),
            start=start,
            end=end,
            granularity=pt.Granularity.WEEK,
            tenant_id="dev-fleet",
            now=NOW,
        )


def test_rollup_ignores_sessions_of_other_projects():
    r = rollup(
        sessions=(
            session("s-ours"),
            session("s-theirs", project_id="other-project", state=pt.SessionState.BLOCKED),
        ),
    )
    assert r.status is pt.ProjectStatus.ON_TRACK
    assert r.active_sessions == 1


def test_rollup_ignores_milestones_of_other_projects():
    r = rollup(
        milestones=(
            milestone("m-ours", due_at=NOW - DAY),
            milestone("m-theirs", project_id="other-project", due_at=NOW - 2 * DAY),
        )
    )
    assert r.overdue_milestone_ids == ("m-ours",)


# ---- drill-down contract -------------------------------------------------------------


def test_drilldown_lists_milestone_session_ids_for_pane_links():
    d = pt.drilldown(
        project(),
        (milestone("m1"), milestone("m2")),
        (
            session("s1", milestone_id="m1"),
            session("s2", milestone_id="m1"),
            session("s3", milestone_id="m2"),
        ),
        NOW,
    )
    by_milestone = {row.milestone_id: row.session_ids for row in d.milestones}
    assert by_milestone["m1"] == ("s1", "s2")
    assert by_milestone["m2"] == ("s3",)
    assert d.rollup.active_sessions == 3
    # Orphan session (milestone not in the list) still counts in the rollup.
    d2 = pt.drilldown(
        project(),
        (milestone("m1"),),
        (session("s1", milestone_id="m1"), session("s9", milestone_id="m9")),
        NOW,
    )
    assert d2.rollup.active_sessions == 2


def test_unassigned_dates_and_unknown_spending_remain_unknown():
    ms = (milestone("unscheduled", due_at=None),)
    sessions = (session("s1", spend=None),)
    d = pt.drilldown(project(), ms, sessions, NOW)
    assert d.milestones[0].due_at is None
    assert d.rollup.spend is None
    assert d.rollup.over_budget is None
    assert not pt.timeline(
        project(), ms, sessions, start=NOW, end=NOW + DAY, granularity=pt.Granularity.WEEK, now=NOW
    )


def test_shared_project_ids_cannot_cross_tenants_in_rollups_or_drilldown():
    other = session("secret", tenant_id="other", state=pt.SessionState.BLOCKED)
    d = pt.drilldown(project(), (milestone("m1"),), (other,), NOW)
    assert d.milestones[0].session_ids == ()
    assert d.rollup.blocked_session_ids == ()
    assert d.rollup.status is pt.ProjectStatus.ON_TRACK
    assert d.rollup.last_event_at is None


def test_judge_failure_orders_open_work_ahead_of_nearer_healthy_work():
    entries = pt.timeline(
        project(),
        (milestone("near", due_at=NOW + DAY), milestone("risk", due_at=NOW + 2 * DAY)),
        (session("s", milestone_id="risk", judge_failed=True),),
        start=NOW,
        end=NOW + 4 * DAY,
        granularity=pt.Granularity.MONTH,
        now=NOW,
    )
    assert [e.milestone_id for e in entries] == ["risk", "near"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
def test_nonfinite_money_is_rejected(value):
    with pytest.raises(pt.TimelineError):
        project(budget=value)
    with pytest.raises(pt.TimelineError):
        session("s", spend=value)


def test_budget_equality_at_currency_precision():
    result = rollup(
        project=project(budget=0.30), sessions=(session("a", spend=0.1), session("b", spend=0.2))
    )
    assert result.spend == 0.3
    assert result.over_budget is False


def test_project_deadline_is_at_risk_after_the_target_without_guessing_completion():
    for due in (None, NOW, NOW + DAY):
        assert (
            pt.rollup_project(
                project=project(target_date=due), milestones=(), sessions=(), now=NOW
            ).derived_status
            == pt.ProjectStatus.ON_TRACK
        )
    report = pt.rollup_project(
        project=project(target_date=NOW - DAY, status_override=pt.ProjectStatus.ON_TRACK),
        milestones=(),
        sessions=(),
        now=NOW,
    )
    assert report.status == pt.ProjectStatus.ON_TRACK
    assert report.derived_status == pt.ProjectStatus.AT_RISK
