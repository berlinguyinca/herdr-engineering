"""Durable session evidence survives compaction and subsequent updates."""

from herdr_engineering.control_plane.work_weekly import weekly_events
from tests.control_plane.test_project_planning_api import database, planning  # noqa: F401


def test_compacted_session_keeps_first_completion(planning):  # noqa: F811
    _, _, _, repo = planning
    for day, status in enumerate(("running", "completed", "completed", "running")):
        repo._now = lambda day=day: 1735689600 + day * 86400
        repo.record_event(
            "session",
            "example",
            "SessionStarted" if not day else "SessionUpdated",
            {"host_id": "old-host", "status": status},
            require_durable=True,
        )
    assert len(repo._events["session", "example"]) == 1
    body = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-06T00:00:00Z")
    assert [(e["kind"], e["occurred_at"], e["host_id"]) for e in body["events"]] == [
        ("started", "2025-01-01T00:00:00Z", "canonical-host"),
        ("finished", "2025-01-02T00:00:00Z", "canonical-host"),
    ]
