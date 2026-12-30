"""The rollout runner must keep polling operations that are still in progress."""
from herdr_engineering.fleet_rollout import _automatic_blocker, _receipt_reason


def test_running_reload_is_pending_without_an_operator_error():
    receipt = {"action": "reload", "status": "running"}
    session = {"status": "pending", "error": _receipt_reason(receipt)}
    host = {"status": "pending", "sessions": {"session": session}}
    assert _automatic_blocker({"hosts": {"host": host}}) is None


def test_terminal_reload_keeps_the_reason():
    assert _receipt_reason({"status": "failed", "error": "invalid revision"}) == "invalid revision"
    assert _receipt_reason({"status": "skipped"})
