"""Checkpoint pruning keeps another release's recent checkpoint across upgrades and rollbacks (real Postgres)."""
import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, _LoopRunner, load_into
from herdr_engineering.control_plane.projection_checkpoint import policy_fingerprint
from herdr_engineering.control_plane.projection_store import FORMAT_VERSION, ProjectionStore
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_projection_store_read import database

MIGRATIONS = str(Path(__file__).parents[2] / 'deploy/control-plane/migrations')
OLD, NEW = '4', '8'
CAPSULE = {'schema': 1}


@pytest.fixture(scope='module')
def dsn():
    pytest.importorskip('asyncpg')
    configured = os.environ.get('HERDR_PERF_PG_DSN')
    if configured:
        yield configured
        return
    from tests.control_plane._private_pg import private_postgres
    with private_postgres() as private:
        if private is None:
            pytest.skip('no postgres binaries')
        yield private


def scenario_in_schema(dsn, scenario):
    async def run():
        async with database(dsn) as (_, conn):
            await scenario(conn, ProjectionStore(conn))
    asyncio.run(run())


async def kept(conn):
    return [tuple(row) for row in await conn.fetch(
        'SELECT code_fingerprint,policy_fingerprint,format_version,frontier FROM projection_checkpoints '
        'ORDER BY checkpoint_id')]


async def age(conn, code, hours):
    await conn.execute("UPDATE projection_checkpoints SET created_at=now()-make_interval(hours => $2) "
                       'WHERE code_fingerprint=$1', code, hours)


async def floor(conn):
    return await conn.fetchval('SELECT replay_floor FROM projection_checkpoint_control')


async def append(conn, event_id, sequence):
    await conn.execute(
        'INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp) '
        "VALUES($1,$2,'ServiceRegistered','service','s','{}',now())", event_id, sequence)


def test_the_publishing_identity_keeps_its_newest_four(dsn):
    async def scenario(conn, store):
        for frontier in range(1, 7):
            await store.publish(OLD, 'p', frontier, CAPSULE)
        assert [row[3] for row in await kept(conn)] == [3, 4, 5, 6]
        assert await floor(conn) == 3

    scenario_in_schema(dsn, scenario)


@pytest.mark.parametrize(('publisher', 'other'), [(OLD, NEW), (NEW, OLD)],
                         ids=['candidate-before-switch', 'previous-release-after-switch'])
def test_another_release_keeps_its_newest_checkpoint_and_change_coverage(dsn, publisher, other):
    async def scenario(conn, store):
        for sequence in range(2):
            await append(conn, f'before-{sequence}', sequence)
        async with store.snapshot() as point:
            frontier = point['position']
        await store.publish(other, 'p', frontier - 1, CAPSULE)
        await store.publish(other, 'p', frontier, CAPSULE)
        for sequence in range(2, 8):
            await append(conn, f'after-{sequence}', sequence)
            async with store.snapshot() as point:
                position = point['position']
            await store.publish(publisher, 'p', position, CAPSULE)
        survivors = await store.candidates(other, 'p')
        assert [row['frontier'] for row in survivors] == [frontier]
        assert len(await store.candidates(publisher, 'p')) == 4
        assert await floor(conn) == frontier
        assert [row['event_id'] for row in await store.changes_after(frontier)] == [
            f'after-{sequence}' for sequence in range(2, 8)]

    scenario_in_schema(dsn, scenario)


def test_an_expired_foreign_checkpoint_is_pruned_and_the_floor_advances(dsn):
    async def scenario(conn, store):
        await store.publish(NEW, 'p', 1, CAPSULE)
        await store.publish(OLD, 'p', 5, CAPSULE)
        await age(conn, NEW, 47)
        await store.publish(OLD, 'p', 6, CAPSULE)
        assert len(await store.candidates(NEW, 'p')) == 1
        assert await floor(conn) == 1
        await age(conn, NEW, 49)
        await store.publish(OLD, 'p', 7, CAPSULE)
        assert await store.candidates(NEW, 'p') == []
        assert await floor(conn) == 5

    scenario_in_schema(dsn, scenario)


def test_only_the_two_newest_foreign_identities_are_kept(dsn):
    async def scenario(conn, store):
        # Identities differ in exactly one of code, policy and format version.
        await store.publish('other-code', 'p', 1, CAPSULE)
        await store.publish(OLD, 'other-policy', 2, CAPSULE)
        await conn.execute(
            'INSERT INTO projection_checkpoints(code_fingerprint,policy_fingerprint,frontier,format_version,'
            "state,checksum) VALUES($1,'p',3,$2,''::bytea,'')", OLD, FORMAT_VERSION + 1)
        await store.publish(OLD, 'p', 4, CAPSULE)
        assert await kept(conn) == [(OLD, 'other-policy', FORMAT_VERSION, 2), (OLD, 'p', FORMAT_VERSION + 1, 3),
                                    (OLD, 'p', FORMAT_VERSION, 4)]
        assert await floor(conn) == 2

    scenario_in_schema(dsn, scenario)


@pytest.fixture
def journal(dsn):
    """A migrated schema plus the production recovery path over it."""
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator

    runner = _LoopRunner()
    schema = 'retention_' + uuid4().hex

    async def prepare():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA {schema}')
        conn = await asyncpg.connect(dsn, server_settings={'search_path': schema})
        await Migrator(conn).apply(MIGRATIONS)
        return admin, conn

    admin, conn = runner.run(prepare())
    sources = []

    def recover(*, publish=False, **policy):
        source = PostgresSource(conn, dsn=dsn, run=runner.run, checkpoint_publish=publish)
        sources.append(source)
        repo = ControlPlaneRepo(now=lambda: 1000, **policy)
        repo.inspector._clock = lambda: 1000
        load_into(repo, source)
        return repo, source

    try:
        yield conn, runner.run, recover
    finally:
        for source in sources:
            if source._history_provider is not None:
                source._history_provider.close()
        runner.run(conn.close())
        runner.run(admin.execute(f'DROP SCHEMA {schema} CASCADE'))
        runner.run(admin.close())
        runner._loop.call_soon_threadsafe(runner._loop.stop)
        runner._thread.join(3)


def test_a_candidate_is_still_recoverable_after_the_old_identity_keeps_publishing(journal):
    """The live fault: the candidate's capsule must survive the old release's next publishes, and recover."""
    conn, run, recover = journal
    candidate = {'host_aliases': {'old-name': 'h'}}   # a different policy fingerprint is a different identity
    assert (policy_fingerprint(ControlPlaneRepo(**candidate)) != policy_fingerprint(ControlPlaneRepo()))

    async def service(event_id, sequence):
        await conn.execute(
            'INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp,'
            "ingest_timestamp) VALUES($1,$2,'ServiceRegistered','service','s',$3,'1970-01-01T00:16:40Z',"
            "'1970-01-01T00:16:40Z'::timestamptz + $2::bigint * interval '1 second')",
            event_id, sequence, json.dumps({'service_name': 'App', 'host_id': 'h', 'description': event_id}))

    async def legacy_history():
        # Rows from before the journal-position migration: the capsule accounts for them as legacy_rows.
        await conn.execute('ALTER TABLE fabric_events DISABLE TRIGGER projection_position_before_write')
        await conn.execute('ALTER TABLE fabric_events DISABLE TRIGGER projection_change_after_write')
        for n in range(3):
            await service(f'legacy-{n}', n)
        await conn.execute('ALTER TABLE fabric_events ENABLE TRIGGER projection_position_before_write')
        await conn.execute('ALTER TABLE fabric_events ENABLE TRIGGER projection_change_after_write')

    run(legacy_history())
    run(service('first', 3))
    recover(publish=True)
    recover(publish=True, **candidate)
    built = run(conn.fetchval('SELECT max(frontier) FROM projection_checkpoints'))
    for n in range(4, 10):
        run(service(f'event-{n}', n))
        if n == 6:
            run(conn.execute("DELETE FROM fabric_events WHERE event_id='legacy-0'"))
        _, old = recover(publish=True)
        assert old.recovery_info['mode'] == 'checkpoint'

    repo, source = recover(**candidate)
    assert source.recovery_info['mode'] == 'checkpoint'
    assert source.recovery_info['frontier'] >= built
    assert repo.get_service('s')['description'] == 'event-9'
    assert len(repo.stream('service', 's')) == 9
    assert run(conn.fetchval('SELECT legacy_rows FROM projection_checkpoint_control')) == 2
    assert run(conn.fetchval('SELECT replay_floor FROM projection_checkpoint_control')) == built
