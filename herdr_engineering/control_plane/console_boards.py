"""Bounded operator board summaries from the development fleet."""

from __future__ import annotations

import heapq
import math
from datetime import UTC, datetime

from .project_planning import _stamp
from .projection_history import DurableHistoryUnavailable
from .redact import redact_text

LIMIT = 100
STALE_SECONDS = 900
_STATES = {
    "running": "working",
    "working": "working",
    "active": "working",
    "busy": "working",
    "waiting_decision": "waiting_decision",
    "waiting_judge": "waiting_judge",
    "blocked": "blocked",
    "idle": "idle",
    "waiting": "waiting",
    "parked": "parked",
    "failed": "dead",
    "crashed": "dead",
    "error": "dead",
    "dead": "dead",
    "done": "finished",
    "completed": "finished",
    "finished": "finished",
    "stopped": "stopped",
    "paused": "paused",
    "paused_quota": "paused_quota",
}


def _text(raw):
    if (
        isinstance(raw, str)
        and raw.strip()
        and raw.isprintable()
        and len(raw) <= 256
        and redact_text(raw) == raw
    ):
        return raw
    return None


def _age(stamp, now):
    instant = _stamp(stamp)
    if instant is None:
        return None
    seconds = now - instant.timestamp()
    return max(0, int(seconds)) if math.isfinite(seconds) and seconds >= -5 else None


def _report(event):
    return (
        event.get("event_type") in {"SessionStarted", "SessionUpdated"}
        and event.get("source_sequence") is None
        and event.get("schema_version", 1) == 1
        and isinstance(event.get("payload"), dict)
        and _text(event["payload"].get("status")) is not None
    )


def _first_report_age(stream, now):
    # Compacted streams can retain only a later heartbeat. Require a
    # contiguous prefix before treating the first retained report as first.
    for sequence, event in enumerate(stream):
        if event.get("sequence") != sequence:
            return None
        if _report(event):
            return _age(event.get("ingest_timestamp"), now)
    return None


def _session(record, now, stream):
    report = next((event for event in reversed(stream) if _report(event)), None)
    if report and report["payload"]["status"] != record.get("status"):
        report = None
    updated = _age(report.get("ingest_timestamp"), now) if report else None
    status = (_text(record.get("status")) or "").strip().lower().replace("-", "_").replace(" ", "_")
    state = _STATES.get(status, "unconfirmed")
    if updated is None or (
        state not in {"dead", "finished", "stopped"} and updated > STALE_SECONDS
    ):
        state = "unconfirmed"
    return {
        "session_id": _text(record.get("session_id")),
        "host_id": _text(record.get("host_id")),
        "agent": _text(record.get("agent_role")),
        "model": _text(record.get("model")),
        "pane_id": _text(record.get("pane_id")),
        "state": state,
        "report_age_seconds": updated,
        "observed_seconds": _first_report_age(stream, now),
        "blocked_on": _text(record.get("blocked_on"))
        if state in {"blocked", "waiting_decision", "waiting_judge"}
        else None,
        "handoff": None,
    }


def coordination(repo, registry, now, lineage=()):
    """Use exact session IDs. Only publish the latest handoff's ID and acknowledged state."""
    with repo._event_lock:
        current = list(repo._sessions.values())
        newest = heapq.nlargest(
            LIMIT, current, key=lambda r: (str(r.get("updated_at") or ""), r["session_id"])
        )
        rows = [
            _session(
                repo._present_host_id(dict(s)),
                now,
                repo._events.get(("session", s["session_id"]), ()),
            )
            for s in newest
        ]
        by_session = {r["session_id"]: r for r in rows if r["session_id"] is not None}
        latest = {}
        for row in registry._with(lineage).values():
            for role in ("source", "target"):
                sid = _text(row[role].get("session_id"))
                if sid not in by_session:
                    continue
                order = (
                    _stamp(row["updated_at"]) or datetime.min.replace(tzinfo=UTC),
                    str(row["handoff_id"]),
                )
                if sid in latest and order <= latest[sid]:
                    continue
                latest[sid] = order
                identifier = _text(row["handoff_id"])
                if identifier is None:
                    by_session[sid]["handoff"] = None
                    continue
                state = {"queued": "sent", "in_progress": "running"}.get(row["state"], row["state"])
                by_session[sid]["handoff"] = {
                    "id": identifier,
                    "state": state
                    if state
                    in {
                        "sent",
                        "running",
                        "claimed",
                        "accepted",
                        "failed",
                        "cancelled",
                        "completed",
                        "rejected",
                        "expired",
                    }
                    else "unknown",
                    "role": role,
                }
    return {
        "items": [r for r in rows if r["session_id"]],
        "total": len(current),
        "truncated": len(current) > LIMIT or len(by_session) < len(rows),
    }


def _host(record, now):
    age = _age(record.get("last_seen"), now)
    reported = _text(record.get("status"))
    return {
        "host_id": _text(record["host_id"]),
        "reported_status": reported,
        "status": reported
        if reported and age is not None and age <= STALE_SECONDS
        else "unconfirmed",
        "report_age_seconds": age,
        "problem_count": len(record.get("problems") or []),
    }


def snapshot(server, lineage, *, operator=False):
    from .watcher_admission import board_health

    repo = server.repo
    now = repo._now()
    sessions = coordination(repo, server.handoffs, now, lineage[0])
    sessions["lineage_status"] = lineage[1]
    machines = repo.list_hosts()
    hosts = [_host(h, now) for h in machines[:LIMIT] if _text(h.get("host_id"))]
    health = {"items": hosts, "total": len(machines), "truncated": len(machines) > len(hosts)}
    health["watchers"] = board_health(server, operator=operator)
    try:
        response = server.planning.read(["projects"], "/api/v1/projects")
    except DurableHistoryUnavailable:
        budget = {"available": False, "items": []}
    else:
        projects = response["projects"]
        budget = {
            "available": True,
            "currency": "USD",
            "as_of": response["as_of"],
            "total": len(projects),
            "truncated": len(projects) > LIMIT,
            "items": [
                {
                    "project_id": _text(p["project_id"]),
                    "budget": p["budget"],
                    "spend": p["spend"],
                    "over_budget": p["over_budget"],
                }
                for p in projects[:LIMIT]
            ],
        }
    if operator:
        budget["watchers"] = health["watchers"].pop("run_budgets", {"available": False, "items": []})
    return {
        "as_of": datetime.fromtimestamp(now, UTC).isoformat(),
        "coordination": sessions,
        "health": health,
        "budget": budget,
        "actions": [],
    }
