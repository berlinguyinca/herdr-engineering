"""Verify that _load_full_into with capture_event_core isolates the checkpoint.

This test verifies that when _load_full_into captures the event core with
capture_event_core=True, the captured core is isolated from subsequent mutations
by the overlay loop. This prevents structured session associations from leaking
into the event-derived checkpoint.
"""
import copy

from herdr_engineering.control_plane.bridge import _load_full_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def test_capture_event_core_isolates_from_overlay_mutations():
    """Verify that capture_event_core=True isolates the checkpoint from overlay mutations.

    When _load_full_into runs with core_override and capture_event_core=True:
    1. The core_override values are transferred to rmissions/rsessions/etc.
    2. capture_event_core captures them (with deepcopy) into repo._checkpoint_event_core
    3. The overlay loop mutates rmissions/rsessions/etc. by adding session associations
    4. The captured event core must NOT see these mutations

    This test verifies step 4: the captured event core is isolated from the
    structured projection's mutations.
    """
    # Create a minimal repo
    repo = ControlPlaneRepo()

    # Create a core_override with a mission that has no sessions yet
    core_override = {
        'missions': {
            'm1': {'mission_id': 'm1', 'title': 'Test Mission', 'sessions': []}
        },
        'sessions': {},
        'hosts': {},
        'services': {},
        'artifacts': {},
    }

    # Create a mock source that returns some sessions
    class MockSource:
        def missions(self):
            return []

        def sessions(self):
            # Return a session that will be overlaid onto m1
            return [
                {
                    'session_id': 's1',
                    'mission_id': 'm1',
                    'agent_role': 'test',
                    'status': 'active',
                }
            ]

        def hosts(self):
            return []

        def services(self):
            return []

        def events(self):
            return []

        @property
        def recovery_info(self):
            return None

    source = MockSource()

    # Call _load_full_into with capture_event_core=True
    _load_full_into(repo, source, core_override=core_override, capture_event_core=True)

    # Verify the structured projection has the session association
    assert 's1' in repo._sessions, "session should be in the structured projection"
    assert 's1' in repo._missions['m1'].get('sessions', []), (
        "session should be associated with mission in structured projection"
    )

    # Verify the captured event core does NOT have the session association
    # (because it was captured BEFORE the overlay loop)
    event_core = repo._checkpoint_event_core
    assert 'missions' in event_core, "event core should have missions"
    assert 'sessions' in event_core.get('missions', {}).get('m1', {}), (
        "event core should have mission m1"
    )
    # The key assertion: the event core's mission should NOT have the session
    captured_mission = event_core['missions']['m1']
    assert 's1' not in captured_mission.get('sessions', []), (
        "event core mission should NOT have session s1 (it was captured before overlay)"
    )


if __name__ == '__main__':
    import pytest
    pytest.main([__file__, '-xvs'])
