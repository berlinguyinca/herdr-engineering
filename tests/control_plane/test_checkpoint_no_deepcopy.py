"""Publishing a checkpoint preserves the live repository state and capsule contents."""

import asyncio
import hashlib
import json

from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.projection_store import ProjectionStore, read_capsule_sections
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_projection_store_read import database
from tests.control_plane.test_projection_store_read import pg_dsn as pg_dsn


def _digest(state) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def test_publishing_checkpoint_preserves_state_digest(pg_dsn):
    async def scenario():
        repo = ControlPlaneRepo()
        mission = repo.create_mission('Ownership regression')
        repo.upsert_session('owner-session', name='Ada', mission_id=mission)
        before = repo.export_state(include_history=False)
        event_core = {name: before[name] for name in CORE_FIELDS}
        capsule = capture_projection(repo, event_core, coverage={'position': 0, 'legacy_rows': 0})
        digest = _digest(capsule)
        async with database(pg_dsn) as (_, conn):
            await ProjectionStore(conn).publish('ownership-code', 'ownership-policy', 0, capsule)
            stored = {section.name: section.value async for section in read_capsule_sections(conn)}
        assert _digest(stored) == _digest(capsule) == digest
        assert _digest(repo.export_state(include_history=False)) == _digest(before)

    asyncio.run(scenario())
