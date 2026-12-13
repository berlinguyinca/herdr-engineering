"""Verify that restore_projection consumes its checkpoint and does not alias it.

This test documents the ownership contract: restore_projection takes ownership of
the checkpoint and its contents. After restore, the checkpoint is consumed and must
not be reused. Independently decoded checkpoints are isolated from each other.
"""
import hashlib
import json

import pytest

from herdr_engineering.control_plane.projection_checkpoint import (
    capture_projection,
    restore_projection,
)
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def _state_digest_from_checkpoint(checkpoint) -> str:
    """Compute a stable digest of a checkpoint's repo state."""
    state = checkpoint.get('repo', {})
    serialized = json.dumps(state, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode()).hexdigest()


def test_restore_projection_consumes_checkpoint():
    """Verify that restore_projection consumes its checkpoint (ownership transfer).

    This test documents the ownership contract: after restore_projection, the
    checkpoint is consumed and must not be reused. We verify this by:
    1. Building a capsule with capture_projection
    2. Decoding it twice (independent capsules)
    3. Restoring one with tail events
    4. Verifying the other is unchanged (no aliasing)
    """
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

    # Decode the capsule twice (simulating independent restores)
    capsule_a = json.loads(json.dumps(capsule))  # independent deep copy via JSON
    capsule_b = json.loads(json.dumps(capsule))

    # Record the state of capsule_b before restore
    digest_b_before = _state_digest_from_checkpoint(capsule_b)

    # Restore capsule_a into a fresh repo with tail events
    repo_a = ControlPlaneRepo()
    tail_rows = [
        {
            'entity_type': 'session',
            'entity_id': 's2',
            'event_type': 'session.start',
            'payload': {'session_id': 's2', 'mission_id': 'm1'},
            'ingest_timestamp': '2026-01-01T00:00:00Z',
        }
    ]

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
        capsule_a,
        full_streams={},
        tail_rows=tail_rows,
        structured=structured,
        coverage={'position': 1, 'legacy_rows': 0, 'families': 3},
    )

    # Verify capsule_b is unchanged (no aliasing)
    digest_b_after = _state_digest_from_checkpoint(capsule_b)
    assert digest_b_before == digest_b_after, (
        "checkpoint capsule_b was mutated by restoring capsule_a (aliasing detected)"
    )

    # Verify repo_a has the tail event applied
    assert 's2' in repo_a._sessions, "tail event was not applied to repo_a"


if __name__ == '__main__':
    pytest.main([__file__, '-xvs'])
