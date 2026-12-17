"""The deployment checkpoint gate uses the candidate's actual PostgreSQL recovery path."""

import asyncio

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource
from herdr_engineering.control_plane.envelope import SourceLedger
from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.projection_recovery import _read_prepared_once
from herdr_engineering.control_plane.projection_store import (
    CheckpointInvalid,
    ProjectionStore,
    encode_capsule_sections,
)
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


def test_checkpoint_cli_requires_explicit_replay_override(pg_dsn, tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    from urllib.parse import urlencode

    async def scenario():
        async with database(pg_dsn) as (schema, conn):
            joiner = '&' if '?' in pg_dsn else '?'
            dsn = pg_dsn + joiner + urlencode({'search_path': schema})
            config = tmp_path / 'fleet.json'
            config.write_text(json.dumps({
                'version': 1,
                'hosts': {},
                'sections': {'control_plane': {'roles': [], 'values': {'pg_dsn': dsn}}},
            }))
            config.chmod(0o600)
            argv = [sys.executable, '-m', 'herdr_engineering.cli', 'control-plane', 'checkpoint',
                    '--fleet-config', str(config)]

            refused = subprocess.run([*argv, '--require-checkpoint'], capture_output=True,
                                     text=True, timeout=60)
            assert refused.returncode == 1
            assert json.loads(refused.stdout)['reason'] == 'schema_rebuild_required'
            assert await conn.fetchval('SELECT count(*) FROM projection_checkpoints') == 0

            rebuilt = subprocess.run(argv, capture_output=True, text=True, timeout=60)
            assert rebuilt.returncode == 0, rebuilt.stderr
            assert json.loads(rebuilt.stdout)['recovery_info']['mode'] == 'full_replay'
            assert await conn.fetchval('SELECT count(*) FROM projection_checkpoints') == 1

            row = await conn.fetchrow('SELECT checkpoint_id, state, checksum FROM projection_checkpoints')
            from herdr_engineering.control_plane.projection_store import decode_checkpoint
            corrupt = decode_checkpoint(row['state'], row['checksum'])
            corrupt['repo'] = []
            packed, checksum = encode_capsule_sections(corrupt)
            await conn.execute('UPDATE projection_checkpoints SET state=$1, checksum=$2 WHERE checkpoint_id=$3',
                               packed, checksum, row['checkpoint_id'])
            migrations = tmp_path / 'migrations'
            migrations.mkdir()
            source_files = Path(__file__).resolve().parents[2] / 'deploy/control-plane/migrations'
            for migration in source_files.glob('*.sql'):
                (migrations / migration.name).symlink_to(migration)
            (migrations / '9900_deploy_gate_probe.sql').write_text('CREATE TABLE deploy_gate_probe (id integer);')
            pending = subprocess.run([*argv, '--migrations', str(migrations), '--require-checkpoint'],
                                     capture_output=True, text=True, timeout=60)
            assert pending.returncode == 1
            assert json.loads(pending.stdout)['reason'] == 'schema_rebuild_required'
            assert await conn.fetchval("SELECT to_regclass('deploy_gate_probe')") is None
            await conn.execute('UPDATE projection_checkpoints SET state=$1, checksum=$2 WHERE checkpoint_id=$3',
                               row['state'], row['checksum'], row['checkpoint_id'])

            accepted = subprocess.run([*argv, '--require-checkpoint'], capture_output=True,
                                      text=True, timeout=60)
            assert accepted.returncode == 0, accepted.stderr
            assert json.loads(accepted.stdout)['recovery_info']['mode'] == 'checkpoint'

    asyncio.run(scenario())
