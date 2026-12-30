"""Planning records and deterministic, tenant-scoped projections for the management console."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum


class TimelineError(ValueError):
    """Invalid input to any timeline/rollup computation."""


class ProjectStatus(StrEnum):
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    BLOCKED = "blocked"


class MilestoneState(StrEnum):
    OPEN = "open"
    DONE = "done"


class SessionState(StrEnum):
    UNKNOWN = "unknown"
    ACTIVE = "active"
    BLOCKED = "blocked"
    DONE = "done"


class Granularity(StrEnum):
    WEEK = "week"
    MONTH = "month"


Now = datetime | Callable[[], datetime]


def _utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise TimelineError(f"{field} requires a timezone-aware timestamp")
    return value.astimezone(UTC)


def _now(value: Now) -> datetime:
    return _utc(value() if callable(value) else value, "now")


def _money(value: float | None, name: str) -> None:
    if value is not None and (
        type(value) not in (int, float) or not math.isfinite(value) or value < 0
    ):
        raise TimelineError(f"{name} requires a finite non-negative amount")


def _nonempty(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TimelineError(f"{field} must be a non-empty string")
    return value


def _enum(value: object, enum_cls: type[StrEnum], field: str) -> None:
    if not isinstance(value, enum_cls):
        raise TimelineError(f"{field} must be a {enum_cls.__name__}, not {type(value).__name__}")


@dataclass(frozen=True)
class Project:
    """A tenant-scoped planning root. Only planning fields; identity is ``project_id``."""

    project_id: str
    tenant_id: str
    name: str
    target_date: datetime | None = None
    status_override: ProjectStatus | None = None
    budget: float | None = None

    def __post_init__(self) -> None:
        _nonempty(self.tenant_id, "tenant_id")
        _nonempty(self.project_id, "project_id")
        _nonempty(self.name, "name")
        if self.target_date is not None:
            object.__setattr__(self, "target_date", _utc(self.target_date, "target_date"))
        if self.status_override is not None:
            _enum(self.status_override, ProjectStatus, "status_override")
        _money(self.budget, "budget")


@dataclass(frozen=True)
class Milestone:
    tenant_id: str
    project_id: str
    milestone_id: str
    title: str
    due_at: datetime | None
    state: MilestoneState = MilestoneState.OPEN

    def __post_init__(self) -> None:
        _nonempty(self.tenant_id, "tenant_id")
        _nonempty(self.project_id, "project_id")
        _nonempty(self.milestone_id, "milestone_id")
        _nonempty(self.title, "title")
        if self.due_at is not None:
            object.__setattr__(self, "due_at", _utc(self.due_at, "due_at"))
        _enum(self.state, MilestoneState, "state")


@dataclass(frozen=True)
class Session:
    tenant_id: str
    project_id: str
    milestone_id: str | None
    session_id: str
    state: SessionState = SessionState.ACTIVE
    spend: float | None = None
    judge_failed: bool = False
    last_event_at: datetime | None = None

    def __post_init__(self) -> None:
        _nonempty(self.tenant_id, "tenant_id")
        _nonempty(self.project_id, "project_id")
        _nonempty(self.session_id, "session_id")
        if self.milestone_id is not None:
            _nonempty(self.milestone_id, "milestone_id")
        _enum(self.state, SessionState, "state")
        _money(self.spend, "spend")
        if not isinstance(self.judge_failed, bool):
            raise TimelineError("judge_failed must be a boolean")
        if self.last_event_at is not None:
            object.__setattr__(self, "last_event_at", _utc(self.last_event_at, "last_event_at"))


@dataclass(frozen=True)
class ProjectTimeline:
    """The per-project rollup: derived status plus the numbers a console home screen shows."""

    project_id: str
    tenant_id: str
    status: ProjectStatus
    derived_status: ProjectStatus
    active_sessions: int
    blocked_session_ids: tuple[str, ...]
    judge_failed_session_ids: tuple[str, ...]
    overdue_milestone_ids: tuple[str, ...]
    spend: float | None
    budget: float | None
    over_budget: bool | None
    last_event_at: datetime | None
    target_date: datetime | None

    def as_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "tenant_id": self.tenant_id,
            "status": self.status.value,
            "derived_status": self.derived_status.value,
            "active_sessions": self.active_sessions,
            "blocked_session_ids": list(self.blocked_session_ids),
            "judge_failed_session_ids": list(self.judge_failed_session_ids),
            "overdue_milestone_ids": list(self.overdue_milestone_ids),
            "spend": self.spend,
            "budget": self.budget,
            "over_budget": self.over_budget,
            "last_event_at": self.last_event_at.isoformat() if self.last_event_at else None,
            "target_date": self.target_date.isoformat() if self.target_date else None,
        }


@dataclass(frozen=True)
class TimelineEntry:
    """One milestone in a timeline window, with the ordering fields the console renders."""

    project_id: str
    tenant_id: str
    milestone_id: str
    title: str
    due_at: datetime
    state: MilestoneState
    overdue: bool
    at_risk: bool
    bucket: datetime  # start of the week/month this entry is grouped under


@dataclass(frozen=True)
class DrilldownMilestone:
    milestone_id: str
    title: str
    due_at: datetime | None
    state: MilestoneState
    session_ids: tuple[str, ...]  # pane deep links, stable ids from the session store


@dataclass(frozen=True)
class Drilldown:
    project_id: str
    rollup: ProjectTimeline
    milestones: tuple[DrilldownMilestone, ...]


def _own_records(
    project: Project, milestones: Sequence[Milestone], sessions: Sequence[Session]
) -> tuple[list[Milestone], list[Session]]:
    """Only records whose ``project_id`` matches this project belong to its rollup."""
    return (
        [
            m
            for m in milestones
            if m.tenant_id == project.tenant_id and m.project_id == project.project_id
        ],
        [
            s
            for s in sessions
            if s.tenant_id == project.tenant_id and s.project_id == project.project_id
        ],
    )


def rollup_project(
    *, project: Project, milestones: Sequence[Milestone], sessions: Sequence[Session], now: Now
) -> ProjectTimeline:
    """Derive the rollup for one project from its own milestone/session records."""
    moment = _now(now)
    my_milestones, my_sessions = _own_records(project, milestones, sessions)

    blocked = sorted(s.session_id for s in my_sessions if s.state is SessionState.BLOCKED)
    judge_failed = sorted(s.session_id for s in my_sessions if s.judge_failed)
    active = sum(1 for s in my_sessions if s.state is SessionState.ACTIVE)
    overdue = sorted(
        m.milestone_id
        for m in my_milestones
        if m.state is MilestoneState.OPEN and m.due_at is not None and m.due_at < moment
    )

    if blocked:
        derived = ProjectStatus.BLOCKED
    elif (
        overdue
        or judge_failed
        or (project.target_date is not None and project.target_date < moment)
    ):
        derived = ProjectStatus.AT_RISK
    else:
        derived = ProjectStatus.ON_TRACK
    status = project.status_override or derived

    amounts = [s.spend for s in my_sessions if s.spend is not None]
    # Match the pricing engine and compare in millionths of one USD.
    spend = round(math.fsum(amounts), 6) if len(amounts) == len(my_sessions) and amounts else None
    last_event = max(
        (s.last_event_at for s in my_sessions if s.last_event_at is not None), default=None
    )
    over_budget = None if project.budget is None or spend is None else spend > project.budget

    return ProjectTimeline(
        project_id=project.project_id,
        tenant_id=project.tenant_id,
        status=status,
        derived_status=derived,
        active_sessions=active,
        blocked_session_ids=tuple(blocked),
        judge_failed_session_ids=tuple(judge_failed),
        overdue_milestone_ids=tuple(overdue),
        spend=spend,
        budget=project.budget,
        over_budget=over_budget,
        last_event_at=last_event,
        target_date=project.target_date,
    )


def _bucket(due_at: datetime, granularity: Granularity) -> datetime:
    if granularity is Granularity.WEEK:
        return (due_at - timedelta(days=due_at.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    return due_at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def portfolio_timeline(
    projects: Sequence[Project],
    milestones: Sequence[Milestone],
    sessions: Sequence[Session],
    *,
    tenant_id: str,
    start: datetime,
    end: datetime,
    granularity: Granularity,
    now: Now,
) -> tuple[TimelineEntry, ...]:
    """Return due work in a half-open UTC window, with overdue and at-risk work first."""
    _nonempty(tenant_id, "tenant_id")
    _enum(granularity, Granularity, "granularity")
    moment, start, end = _now(now), _utc(start, "start"), _utc(end, "end")
    if start >= end:
        raise TimelineError("window start must be before end")
    allowed = {p.project_id for p in projects if p.tenant_id == tenant_id}
    risk = {
        (s.project_id, s.milestone_id)
        for s in sessions
        if s.tenant_id == tenant_id and (s.judge_failed or s.state == SessionState.BLOCKED)
    }
    entries = []
    for item in milestones:
        due = item.due_at
        if (
            item.tenant_id != tenant_id
            or item.project_id not in allowed
            or due is None
            or not start <= due < end
        ):
            continue
        active = item.state == MilestoneState.OPEN
        overdue = active and due < moment
        at_risk = overdue or (active and (item.project_id, item.milestone_id) in risk)
        entries.append(
            TimelineEntry(
                item.project_id,
                tenant_id,
                item.milestone_id,
                item.title,
                due,
                item.state,
                overdue,
                at_risk,
                _bucket(due, granularity),
            )
        )
    return tuple(
        sorted(
            entries,
            key=lambda e: (not e.overdue, not e.at_risk, e.due_at, e.project_id, e.milestone_id),
        )
    )


def timeline(
    project: Project,
    milestones: Sequence[Milestone],
    sessions: Sequence[Session],
    *,
    start: datetime,
    end: datetime,
    granularity: Granularity,
    tenant_id: str | None = None,
    now: Now,
) -> tuple[TimelineEntry, ...]:
    if tenant_id is not None and tenant_id != project.tenant_id:
        raise TimelineError("tenant mismatch")
    return portfolio_timeline(
        [project],
        milestones,
        sessions,
        tenant_id=project.tenant_id,
        start=start,
        end=end,
        granularity=granularity,
        now=now,
    )


def drilldown(
    project: Project, milestones: Sequence[Milestone], sessions: Sequence[Session], now: Now
) -> Drilldown:
    """Project -> milestone -> session ids, the contract the console drills into panes with."""
    moment = _now(now)
    my_milestones, my_sessions = _own_records(project, milestones, sessions)
    by_milestone: dict[str, list[str]] = {}
    for s in sorted(my_sessions, key=lambda s: s.session_id):
        if s.milestone_id is not None:
            by_milestone.setdefault(s.milestone_id, []).append(s.session_id)
    rows = tuple(
        DrilldownMilestone(
            milestone_id=m.milestone_id,
            title=m.title,
            due_at=m.due_at,
            state=m.state,
            session_ids=tuple(by_milestone.get(m.milestone_id, ())),
        )
        for m in sorted(my_milestones, key=lambda m: (m.due_at is None, m.due_at, m.milestone_id))
    )
    return Drilldown(
        project_id=project.project_id,
        rollup=rollup_project(
            project=project, milestones=milestones, sessions=sessions, now=moment
        ),
        milestones=rows,
    )
