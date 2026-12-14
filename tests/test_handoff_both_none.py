"""Test for the both-None case in _successor_not_grown: a succeeded event without a successor_session_id
should not gate a session that also has no session_id."""
from pathlib import Path

from herdr_engineering.handoff_adapters.base import Harness
from herdr_engineering.handoff_controller.events import Colour, HandoffEvent
from tests.test_handoff_controller_run import World


def test_both_none_session_id_does_not_gate_successor(tmp_path: Path) -> None:
    """A succeeded event without a successor_session_id and a session without a session_id should not
    match: the gate must not apply. The session should trigger normally."""
    w = World(tmp_path)
    # Event with successor_session_id=None (the 13th positional argument)
    w.ctl.log.append(HandoffEvent("handoff.succeeded", "2026-12-10T00:00:00Z", "c0", "p1", "s-p1", Harness.CLAUDE,
                                  "handoff_" + "0" * 32, None, None, Colour.GREEN, "source_kept", 90.0, "p2", None))
    
    # Create a pane with session_id=None by not creating a transcript file for it
    # The World.controller() locate function returns None when there's no transcript
    pane = w.pane("p2", status="idle", name="claude", tab="t1")
    # Don't call w.session("p2", ...) which would create a transcript and give it a session_id
    
    w.tick(pane)
    
    # Should trigger normally, not be gated by successor_not_grown
    assert "handoff.triggered" in w.names("p2")
    assert "successor_not_grown" not in [e.reason for e in w.events("p2")]