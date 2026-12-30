"""Read-only management console. All HTTP reads are scoped to the dev fleet."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote, urlsplit

from ..llm_session_id import dashboard_form
from . import project_timeline as pt
from . import usage_spend
from .projection_history import DurableHistoryUnavailable

TENANT = "dev-fleet"


async def read_plan(pool, tenant_id):
    async with (
        pool.acquire(timeout=5) as conn,
        conn.transaction(readonly=True, isolation="repeatable_read"),
    ):
        projects = await conn.fetch(
            "SELECT * FROM console_project WHERE tenant_id=$1 ORDER BY project_id", tenant_id
        )
        milestones = await conn.fetch(
            "SELECT * FROM console_milestone WHERE tenant_id=$1 ORDER BY project_id,milestone_id",
            tenant_id,
        )
        links = await conn.fetch(
            "SELECT * FROM console_session_link WHERE tenant_id=$1 ORDER BY session_id", tenant_id
        )
    return projects, milestones, links


def _session_state(row):
    state = row.get("status")
    if state == "blocked":
        return pt.SessionState.BLOCKED
    if state in ("active", "working", "running", "waiting"):
        return pt.SessionState.ACTIVE
    if state in ("complete", "completed", "done", "stopped", "failed"):
        return pt.SessionState.DONE
    return pt.SessionState.UNKNOWN


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.utcoffset() is not None else None
    except (OverflowError, ValueError):
        return None


def _spending(repo, prices, links):
    usage = getattr(repo._sink, "hourly_usage", None)
    if not links or not prices or usage is None:
        return {}
    costs = {}
    try:
        rows = usage.read()
    except Exception as exc:
        raise DurableHistoryUnavailable(type(exc).__name__) from None
    linked = {(r["project_id"], r["session_id"]) for r in links}
    resolved = {}
    for row in rows:
        if row["source"] != "llm-proxy":
            continue
        raw = row["session_id"]
        if not raw:
            continue
        if raw not in resolved:
            resolved[raw] = repo.resolve_usage_session(raw)["session_id"]
        project = row["project"]
        sid = resolved[raw]
        if sid is None:
            candidates = {s for s in (raw, dashboard_form(raw)) if (project, s) in linked}
            if len(candidates) != 1:
                continue
            sid = candidates.pop()
        key = (project, sid)
        if key not in linked:
            continue
        price = usage_spend.price_for(prices, row["model"] or "")
        if row.get("usage_known") is not True or not price or (key in costs and costs[key] is None):
            costs[key] = None
            continue
        tokens = {
            "input": row["input_tokens"],
            "output": row["output_tokens"],
            "cache_read": row["cache_read_tokens"],
        }
        costs[key] = costs.get(key, 0) + usage_spend.cost(price, tokens, cached_in_input=True)
    return costs


def _date(value, default):
    if value is None:
        return default
    if len(value) == 10:
        value += "T00:00:00Z"
    stamp = _stamp(value)
    if stamp is None:
        raise ValueError("dates must be ISO dates or timezone-aware timestamps")
    return stamp


class PlanningBoard:
    def __init__(self, repo, prices):
        self.repo = repo
        self.prices = prices
        self._lock = threading.Lock()
        self._expires = 0.0
        self._cache = None

    def _snapshot(self):
        with self._lock:
            if self._cache is not None and time.monotonic() < self._expires:
                return self._cache
            reader = getattr(self.repo._durable_history, "planning_records", None)
            if reader is None:
                raise DurableHistoryUnavailable("planning storage unavailable")
            projects, milestones, links = reader(TENANT)
            costs = _spending(self.repo, self.prices, links)
            sessions = []
            targets = {}
            # Only explicit links are authoritative. Unassigned sessions stay in the inventory.
            with self.repo._event_lock:
                for link in links:
                    sid = link["session_id"]
                    record = self.repo._present_host_id(dict(self.repo._sessions.get(sid) or {}))
                    sessions.append(
                        pt.Session(
                            TENANT,
                            link["project_id"],
                            link["milestone_id"],
                            sid,
                            _session_state(record),
                            costs.get((link["project_id"], sid)),
                            link["judge_failed"],
                            _stamp(record.get("updated_at")),
                        )
                    )
                    targets[sid] = {
                        "session_id": sid,
                        "host_id": record.get("host_id"),
                        "pane_id": record.get("pane_id"),
                        "href": "#/herd/session/" + quote(sid, safe="") if record else None,
                    }
            roots = [
                pt.Project(
                    r["project_id"],
                    TENANT,
                    r["name"],
                    r["target_date"],
                    pt.ProjectStatus(r["status_override"]) if r["status_override"] else None,
                    float(r["budget_usd"]) if r["budget_usd"] is not None else None,
                )
                for r in projects
            ]
            items = [
                pt.Milestone(
                    TENANT,
                    r["project_id"],
                    r["milestone_id"],
                    r["title"],
                    r["due_at"],
                    pt.MilestoneState(r["state"]),
                )
                for r in milestones
            ]
            repos = {r["project_id"]: r["repository_id"] for r in projects}
            issues = {(r["project_id"], r["milestone_id"]): r["issue_number"] for r in milestones}
            now = datetime.fromtimestamp(self.repo._now(), UTC)
            grouped_items = defaultdict(list)
            grouped_sessions = defaultdict(list)
            for m in items:
                grouped_items[m.project_id].append(m)
            for session in sessions:
                grouped_sessions[session.project_id].append(session)
            details = {
                p.project_id: pt.drilldown(
                    p, grouped_items[p.project_id], grouped_sessions[p.project_id], now
                )
                for p in roots
            }
            self._cache = roots, items, sessions, targets, repos, issues, details, now
            self._expires = time.monotonic() + 30
            return self._cache

    def read(self, parts, path):
        query = parse_qs(urlsplit(path).query, keep_blank_values=True)
        valid = {"start", "end", "granularity"} if parts == ["timeline"] else set()
        if query.keys() - valid or any(len(values) != 1 for values in query.values()):
            raise ValueError("unsupported planning filter")
        roots, items, sessions, targets, repos, issues, details, now = self._snapshot()
        if parts == ["timeline"]:
            unit = pt.Granularity(query.get("granularity", ["week"])[0])
            start = _date(query.get("start", [None])[0], pt._bucket(now, unit))
            if "end" in query:
                end = _date(query["end"][0], start)
            else:
                try:
                    end = (
                        start + timedelta(days=7)
                        if unit == pt.Granularity.WEEK
                        else (pt._bucket(start, unit) + timedelta(days=32)).replace(day=1)
                    )
                except OverflowError:
                    raise ValueError("invalid timeline window") from None
            rows = pt.portfolio_timeline(
                roots,
                items,
                sessions,
                tenant_id=TENANT,
                start=start,
                end=end,
                granularity=unit,
                now=now,
            )
            calendar = [
                {
                    **asdict(e),
                    "kind": "milestone",
                    "due_at": e.due_at.isoformat(),
                    "bucket": e.bucket.isoformat(),
                }
                for e in rows
            ]
            for project in roots:
                due = project.target_date
                if project.tenant_id != TENANT or due is None or not start <= due < end:
                    continue
                status = details[project.project_id].rollup.status
                calendar.append(
                    {
                        "kind": "project_deadline",
                        "tenant_id": TENANT,
                        "project_id": project.project_id,
                        "milestone_id": None,
                        "title": project.name,
                        "due_at": due.isoformat(),
                        "bucket": pt._bucket(due, unit).isoformat(),
                        "state": status.value,
                        "overdue": due < now,
                        "at_risk": due < now or status != pt.ProjectStatus.ON_TRACK,
                    }
                )
            calendar.sort(
                key=lambda e: (
                    not e["overdue"],
                    not e["at_risk"],
                    datetime.fromisoformat(e["due_at"]),
                    e["project_id"],
                    e["milestone_id"] or "",
                )
            )
            return {
                "as_of": now.isoformat(),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "granularity": unit.value,
                "entries": calendar,
            }
        if parts == ["projects"]:
            return {
                "as_of": now.isoformat(),
                "projects": [
                    {
                        **details[p.project_id].rollup.as_dict(),
                        "name": p.name,
                        "repository_id": repos[p.project_id],
                    }
                    for p in roots
                ],
            }
        if len(parts) == 2 and parts[0] == "projects":
            root = next((p for p in roots if p.project_id == parts[1]), None)
            if root is not None:
                detail = details[root.project_id]
                return {
                    **detail.rollup.as_dict(),
                    "as_of": now.isoformat(),
                    "name": root.name,
                    "repository_id": repos[root.project_id],
                    "unassigned_sessions": [
                        targets[s.session_id]
                        for s in sessions
                        if s.tenant_id == TENANT
                        and s.project_id == root.project_id
                        and s.milestone_id is None
                    ],
                    "milestones": [
                        {
                            "milestone_id": m.milestone_id,
                            "title": m.title,
                            "state": m.state.value,
                            "due_at": m.due_at.isoformat() if m.due_at else None,
                            "issue_number": issues[root.project_id, m.milestone_id],
                            "sessions": [targets[s] for s in m.session_ids],
                        }
                        for m in detail.milestones
                    ],
                }
        raise KeyError("unknown project")
