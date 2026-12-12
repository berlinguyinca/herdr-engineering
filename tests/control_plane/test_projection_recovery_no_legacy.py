"""The prepared-checkpoint read path must not touch the legacy recovery tables.

Issue #1038: the `recovery_checkpoint_active` EXISTS query at
projection_recovery.py ran unguarded, so a database without the four legacy
recovery tables (migration 0015) raised UndefinedTableError instead of simply
preparing the candidate. The read path must guard the query with a table-exists
check (or drop it), keep behaviour for databases that still have the tables,
and work on a real Postgres where the tables are absent.
"""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest

DSN = os.environ.get('HERDR_PERF_PG_DSN')
MIGRATIONS = Path(__file__).parents[2] / 'deploy/control-plane/migrations'
LEGACY_TABLES = (
    'recovery_checkpoint_manifests',
    'recovery_checkpoint_rows',
    'recovery_checkpoint_covered',
    'recovery_checkpoint_active',
)


def _read_source():
    path = Path(__file__).parents[2] / 'herdr_engineering/control_plane/projection_recovery.py'
    return path.read_text()


def test_legacy_query_is_guarded_by_table_exists():
    """Static guard: the recovery_checkpoint_active read must be conditional.

    The query may stay for databases that still have the legacy tables, but it
    must never run against a database without them: the code must check the
    table exists (to_regclass / information_schema) before the EXISTS query,
    or drop the query entirely.
    """
    source = _read_source()
    # Every reference to the legacy table must sit behind a to_regclass guard
    # on the same or a preceding line; the unguarded direct EXISTS read must
    # never run alone.
    lines = source.splitlines()
    for index, line in enumerate(lines):
        if 'recovery_checkpoint_active' not in line:
            continue
        stripped = line.strip()
        if stripped.startswith('#'):
            continue  # comments are not queries
        window = '\n'.join(lines[max(0, index - 2):index + 1])
        assert 'to_regclass' in window, (
            f'unguarded legacy read at line {index + 1}: {stripped}; '
            'guard it with a to_regclass check or remove it'
        )


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_recovery_prepares_candidate_without_legacy_tables():
    """Integration: a real Postgres without the four legacy tables prepares the candidate."""
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator
    from herdr_engineering.control_plane.projection_checkpoint import (
        code_fingerprint,
        policy_fingerprint,
    )
    from herdr_engineering.control_plane.envelope import SourceLedger
    from herdr_engineering.control_plane.projection_store import ProjectionStore, encode_checkpoint
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    async def scenario():
        admin = await asyncpg.connect(DSN)
        schema = 'nolegacy_' + uuid4().hex
        await admin.execute(f'CREATE SCHEMA {schema}')
        conn = await asyncpg.connect(DSN, server_settings={'search_path': schema})
        try:
            await Migrator(conn).apply(str(MIGRATIONS))
            # Drop the four legacy recovery tables; migration 0046 (projection
            # checkpoints) is the authoritative path and must survive.
            for table in LEGACY_TABLES:
                await conn.execute(f'DROP TABLE IF EXISTS {table} CASCADE')
            assert not await conn.fetchval("SELECT to_regclass('recovery_checkpoint_active') IS NOT NULL")

            # No capsule published: the guarded branch (not candidates and not
            # checkpoint_publish) runs the to_regclass check, and with no legacy
            # tables the read must fall through to the complete-replay path
            # instead of raising UndefinedTableError on recovery_checkpoint_active.
            from herdr_engineering.control_plane import projection_recovery
            from herdr_engineering.control_plane.bridge import PostgresSource

            identity = code_fingerprint()
            policy = policy_fingerprint(ControlPlaneRepo())
            store = ProjectionStore(conn)
            assert await store.available()
            assert await store.candidates(identity, policy) == []

            repo = ControlPlaneRepo()
            source = PostgresSource(conn, run=None, dsn=DSN,
                                    use_checkpoints=True, checkpoint_publish=False)
            # The factories are normally set by _recover_repository; provide the
            # same ones so the complete-replay path can run.
            source._checkpoint_inspector_clock = repo.inspector._clock
            source._checkpoint_inspector_factory = repo.inspector.empty_like
            source._checkpoint_ledger_factory = lambda: SourceLedger(now=repo._now)
            result = await projection_recovery._read_prepared_once(source, identity, policy)
            # The complete-replay path ran (never None, never a legacy-table
            # error): an empty journal yields checkpoint=None with the full
            # journal scan (raw_rows == 0 here).
            assert result is not None, 'the read path returned nothing'
            assert result['checkpoint'] is None
            assert result['rows'] == []
            assert result['coverage']['raw_rows'] == 0
        finally:
            await conn.close()
            await admin.execute(f'DROP SCHEMA {schema} CASCADE')
            await admin.close()

    asyncio.run(scenario())
