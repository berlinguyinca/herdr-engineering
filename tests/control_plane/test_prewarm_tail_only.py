"""The deploy prewarm folds only the tail when a compatible capsule exists (real PostgreSQL).

Issue #1039: refresh_checkpoint must load the live capsule, read only the rows
above its watermark and fold them (mode=checkpoint, tail_events=N), falling back
to the full replay only when no compatible capsule exists (mode=full_replay).
"""

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from herdr_engineering.control_plane.projection_refresh import refresh_checkpoint

DSN = os.environ.get('HERDR_PERF_PG_DSN')
PAYLOAD = {'service_name': 'S', 'host_id': 'h', 'port': 8000, 'status': 'healthy'}
pytestmark = pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')


@asynccontextmanager
async def schema():
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator

    admin = await asyncpg.connect(DSN)
    name = 'prewarm_' + uuid4().hex
    await admin.execute(f'CREATE SCHEMA {name}')
    conn = await asyncpg.connect(DSN, server_settings={'search_path': name})
    try:
        await Migrator(conn).apply(str(Path(__file__).parents[2] / 'deploy/control-plane/migrations'))
        yield name, conn
    finally:
        await conn.close()
        await admin.execute(f'DROP SCHEMA {name} CASCADE')
        await admin.close()


def dsn_for(name):
    joiner = '&' if '?' in DSN else '?'
    return f'{DSN}{joiner}{urlencode({"search_path": name})}'


async def put(conn, event_id, sequence, identity, event_type, second):
    await conn.execute(
        'INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,'
        'source_timestamp,ingest_timestamp) VALUES($1,$2,$3,$4,$5,$6,to_timestamp($7),to_timestamp($7))',
        event_id, sequence, event_type, 'service', identity, json.dumps(PAYLOAD), float(second))


def test_prewarm_folds_only_the_tail_when_a_compatible_capsule_exists():
    """1000 rows, capsule published, 100 tail rows appended; the second prewarm reads exactly those 100."""
    import asyncio

    async def scenario():
        async with schema() as (name, conn):
            # 1000 observation rows across one service.
            for n in range(1000):
                await put(conn, f'svc-{n}', n, 'svc-0', 'ServiceListenerObserved', 1000 + n)
            # Publish a capsule over the full journal via the production path.
            result = refresh_checkpoint(dsn_for(name))
            first = result['recovery_info']
            assert first['mode'] == 'full_replay', first
            frontier = first['frontier']
            assert frontier >= 1000, first

            # Append exactly 100 tail rows after the capsule frontier.
            for n in range(1000, 1100):
                await put(conn, f'tail-{n}', n + 10000, 'svc-0', 'ServiceListenerObserved', 2000 + n)
            result = refresh_checkpoint(dsn_for(name))
            second = result['recovery_info']
            assert second['mode'] == 'checkpoint', second
            # The tail-only path scans only the 100 rows after the frontier.
            assert second['tail_events'] == 100, second
            assert second['event_rows_scanned'] == 100, second
            assert second['frontier'] > frontier, second

    asyncio.run(scenario())


def test_prewarm_falls_back_to_full_replay_without_a_compatible_capsule():
    """No capsule at all: the prewarm must do the complete replay, never tail-only."""
    import asyncio

    async def scenario():
        async with schema() as (name, conn):
            for n in range(50):
                await put(conn, f'svc-{n}', n, 'svc-0', 'ServiceListenerObserved', 1000 + n)
            result = refresh_checkpoint(dsn_for(name))
            info = result['recovery_info']
            assert info['mode'] == 'full_replay', info
            assert info['event_rows_scanned'] == 50, info

    asyncio.run(scenario())
