"""Verify restore takes ownership of its decoded checkpoint state."""

import json

from herdr_engineering.control_plane.projection_checkpoint import (
    capture_projection,
    restore_projection,
)
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def test_restore_projection_consumes_checkpoint():
    """The restore mutates its checkpoint and adopts the decoded mission records."""
    # Build a minimal repository with some state
    repo = ControlPlaneRepo()
    repo._missions['m1'] = {'mission_id': 'm1', 'title': 'Test Mission', 'sessions': []}
    repo._sessions['s1'] = {'session_id': 's1', 'mission_id': 'm1'}
    repo._hosts['h1'] = {'host_id': 'h1', 'hostname': 'test-host'}
    repo._services['svc1'] = {'service_id': 'svc1', 'host_id': 'h1', 'port': 8080}

    # Build a capsule from the repo (capture_projection requires event_core)
    event_core = {
        'missions': repo._missions,
        'sessions': repo._sessions,
        'hosts': repo._hosts,
        'services': repo._services,
        'artifacts': {},
    }
    capsule = capture_projection(repo, event_core, coverage={'position': 0, 'legacy_rows': 0, 'families': 3})

    decoded = json.loads(json.dumps(capsule))
    state = decoded['repo']
    original_mission = state['missions']['m1']
    assert 'scheduler_reservations' in state

    repo_a = ControlPlaneRepo()
    # restore_projection expects structured to be a dict of the structured tables
    structured = {
        'missions': [],
        'sessions': [],
        'hosts': [],
        'services': [],
        'artifacts': [],
    }

    restore_projection(
        repo_a,
        decoded,
        full_streams={},
        tail_rows=[],
        structured=structured,
        coverage={'position': 1, 'legacy_rows': 0, 'families': 3},
    )

    assert 'scheduler_reservations' not in state
    assert repo_a._missions['m1'] is original_mission
    assert 's1' in repo_a._sessions
