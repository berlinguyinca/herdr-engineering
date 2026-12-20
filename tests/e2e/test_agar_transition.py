"""Check the default server separately from the legacy collaboration scenarios."""
from tests.e2e.harness import Plane


def test_room_chat_retired_by_default(tmp_path):
    plane = Plane(tmp_path, users=["alice", "bob"])
    plane.collab.pop("legacy_chat", None)  # exercise an unconfigured deployment
    plane.start()
    try:
        _, room = plane.make_room("alice")
        path = f"/rooms/{room}"
        body = {"text": "never forward", "idempotency_key": "one"}
        assert plane.c("POST", path + "/messages", body, user="bob").status == 404
        result = plane.c("POST", path + "/messages", body, user="alice")
        assert result.status == 410 and result.body["code"] == "chat_retired"
        assert plane.c("GET", path, user="alice").body["chat_enabled"] is False
        history = plane.c("GET", path + "/events", user="alice")
        assert history.status == 200 and "never forward" not in str(history.body)
    finally:
        plane.stop()


def test_legacy_chat_requires_explicit_opt_in(tmp_path):
    plane = Plane(tmp_path, users=["alice"], collab={"legacy_chat": True})
    plane.start()
    try:
        _, room = plane.make_room("alice")
        result = plane.c("POST", f"/rooms/{room}/messages",
                         {"text": "compatibility", "idempotency_key": "one"}, user="alice")
        assert result.status == 201
    finally:
        plane.stop()
