"""The deployment checkpoint gate uses the candidate's actual PostgreSQL recovery path."""

import asyncio

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource
from herdr_engineering.control_plane.envelope import SourceLedger
from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.projection_recovery import _read_prepared_once
from herdr_engineering.control_plane.projection_store import CheckpointInvalid, ProjectionStore
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_projection_store_read import database
from tests.control_plane.test_projection_store_read import pg_dsn as pg_dsn


def test_deploy_requires_a_verified_compatible_checkpoint(pg_dsn):
    async def scenario():
        async with database(pg_dsn) as (_, conn):
            source = PostgresSource(conn, run=asyncio.run, dsn=pg_dsn, require_checkpoint=True)
            store = ProjectionStore(conn)
            repo = ControlPlaneRepo()
            coverage = {'position': 0, 'legacy_rows': 0, 'raw_rows': 0, 'public_rows': 0}
            capsule = capture_projection(repo, {name: {} for name in CORE_FIELDS}, coverage=coverage)
            await store.publish('old-image', 'policy', 0, capsule)
            with pytest.raises(CheckpointInvalid, match='schema_rebuild_required'):
                await _read_prepared_once(source, 'candidate-image', 'policy')

            await store.publish('candidate-image', 'policy', 0, capsule)
            prepared = await _read_prepared_once(source, 'candidate-image', 'policy')
            assert prepared['checkpoint']['coverage'] == coverage

            await conn.execute("UPDATE projection_checkpoints SET checksum=$1 WHERE code_fingerprint=$2",
                               '0' * 64, 'candidate-image')
            with pytest.raises(CheckpointInvalid, match='schema_rebuild_required'):
                await _read_prepared_once(source, 'candidate-image', 'policy')

            source.require_checkpoint = False
            source._checkpoint_inspector_factory = repo.inspector.empty_like
            source._checkpoint_ledger_factory = lambda: SourceLedger(now=repo._now)
            replay = await _read_prepared_once(source, 'candidate-image', 'policy')
            assert replay['checkpoint'] is None
            assert replay['rows'] == []

    asyncio.run(scenario())
