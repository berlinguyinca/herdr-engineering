# ruff: noqa: F811  (pytest fixtures are imported by name from the sibling test modules)
"""Retired agent messaging routes stay absent on both listeners."""
from __future__ import annotations

import pytest

from tests.control_plane.test_collab import BASE
from tests.control_plane.test_collab_public import (  # noqa: F401
    H,
    connect,
    main_api,
    stack,
)

PUBLIC = "https://localdev.example.org/"


def send(api, room, text="hello", *, agent=None, mid="m-1", rid=1, headers=None, parts=None, ctx=True):
    msg = {"role": "user", "messageId": mid, "parts": parts if parts is not None else [{"kind": "text", "text": text}]}
    if ctx:
        msg["contextId"] = room
    body = {"jsonrpc": "2.0", "id": rid, "method": "message/send", "params": {"message": msg}}
    h = {**H, **(headers or {})}
    if agent:
        h["Authorization"] = f"Agent {agent['credential']}"
        h["X-Herdr-Device"] = agent["device_id"]
    return api.call("POST", "/a2a", body, headers=h)


@pytest.fixture
def room(stack):
    stack.svc.public_config["public_url"] = PUBLIC
    api = stack.pub
    s, p = stack.main.call("POST", f"{BASE}/projects", {"name": "p"}, user="alice", headers=H)
    s, r = stack.main.call("POST", f"{BASE}/projects/{p['project_id']}/rooms", {"name": "r"}, user="alice", headers=H)
    agent = connect(stack.main, "alice")
    s, _ = stack.main.call("POST", f"{BASE}/rooms/{r['room_id']}/agents",
                           {"agent_id": agent["agent_id"], "actions": ["read", "post"]}, user="alice", headers=H)
    assert s == 201
    return type("R", (), dict(stack=stack, api=api, id=r["room_id"], agent=agent, pid=p["project_id"]))


def events(room):
    s, out = room.stack.main.call("GET", f"{BASE}/rooms/{room.id}/events", user="alice", headers=H)
    assert s == 200
    return [e for e in out["events"] if e["event_type"] == "message"]


def test_retired_routes_cannot_publish_or_advertise(room):
    before = events(room)
    assert send(room.api, room.id, agent=room.agent)[0] == 404
    assert events(room) == before
    assert room.api.call("GET", "/.well-known/agent-card.json", headers=H)[0] == 404


def test_a2a_is_not_served_on_the_dashboard_listener(room):
    for path in ("/a2a", "/.well-known/agent-card.json"):
        assert room.stack.main.call("POST" if path == "/a2a" else "GET", path, {} if path == "/a2a" else None,
                                    headers=H)[0] in (401, 404)
