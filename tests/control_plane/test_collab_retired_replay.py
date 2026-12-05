# ruff: noqa: F811  (pytest fixtures are imported by name from the sibling test modules)
"""An old collab log written while the assistant features existed must still replay: startup must not crash on the
event kinds of the retired runtime, briefs and external-action slices (their agents replay as revoked)."""
from __future__ import annotations

from herdr_engineering.control_plane.collab import CollabService, StaticTokenAuthenticator
from tests.control_plane.test_collab_tasks import USERS, W, _digest, svc  # noqa: F401

_BASE = {"org_id": "o", "correlation_id": "c", "created_at": "2026-01-01T00:00:00Z", "actor_user_id": "alice",
         "actor_agent_id": None}


def _retired_rows(start: int, room_id: str, project_id: str) -> list[dict]:
    payloads = [
        ("assistant_runtime_claimed", {"agent_id": "agent_old", "device_id": "dev_old", "secret_digest": "d",
                                       "credential_expires_at": "2027-01-01T00:00:00Z"}),
        ("assistant_package_registered", {"package_id": "pkg", "digest": "d"}),
        ("assistant_runtime_host_attested", {"host_id": "h"}),
        ("assistant_runtime_requested", {"request_id": "r", "agent_id": "agent_old"}),
        ("assistant_runtime_heartbeat", {"agent_id": "agent_old"}),
        ("assistant_runtime_reported", {"agent_id": "agent_old", "report": {}}),
        ("assistant_runtime_cancel_requested", {"request_id": "r"}),
        ("assistant_runtime_expired", {"request_id": "r"}),
        ("team_issue_target_set", {"room_id": room_id, "team_id": "team_x", "repo": "o/n"}),
        ("external_action_filed", {"room_id": room_id, "action_id": "ea1", "kind": "issue", "team_id": "team_x"}),
        ("external_action_decided", {"room_id": room_id, "action_id": "ea1", "decision": "approve"}),
        ("suggestion_submitted", {"room_id": room_id, "project_id": project_id, "suggestion_id": "sg_brief",
                                  "text": "brief", "digest": "d", "taint": ["external"], "created_epoch": 1.0,
                                  "brief_key": "k", "reference": "ref", "topic": "t", "sender_class": "known",
                                  "flagged": False, "attachments": 0, "team_id": "team_x"}),
    ]
    return [{"event_id": f"ev{i}", "entity_type": "collab", "entity_id": "s", "sequence": start + i,
             "event_type": t, "payload": {**_BASE, **p}} for i, (t, p) in enumerate(payloads)]


def test_a_log_with_retired_assistant_events_replays_without_crashing(svc):
    w = W(svc)
    project_id = svc._rooms[w.room]["project_id"]
    rows = list(svc._log)
    rows += _retired_rows(len(rows) + 1, w.room, project_id)
    fresh = CollabService(StaticTokenAuthenticator({u: _digest(t) for u, t in USERS.items()}), now=svc.clock)
    assert fresh.hydrate(rows) == len(rows)
    assert fresh._agents["agent_old"]["status"] == "revoked"
    assert w.room in fresh._rooms and fresh.seq == len(rows)
