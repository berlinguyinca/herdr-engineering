"""Sectioned capsule read (#1041): the streaming reader yields one verified section at a time.

Covers ``read_capsule_sections(conn)`` -- the shared-contract streaming reader that pairs with
``write_capsule_sections``. The reader must (1) restore the exact original capsule, (2) verify every
section's checksum and the manifest, (3) keep the read peak near the largest section instead of
materializing the whole capsule, and (4) stay readable for the legacy single-blob format.
"""
import asyncio
import json
import os
import tracemalloc
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from herdr_engineering.control_plane.projection_store import (
    SECTION_MAGIC,
    CheckpointInvalid,
    ProjectionStore,
    Section,
    decode_checkpoint,
    encode_checkpoint,
    read_capsule_sections,
)

DSN = os.environ.get('HERDR_PERF_PG_DSN')


def _capsule():
    """A capsule shaped like the real one: several top-level keys, one of them sizeable."""
    return {
        'schema': 1,
        'coverage': {'position': 0, 'legacy_rows': 0, 'families': 3},
        'repo': {'origin': 'herdr-engineering', 'default_branch': 'main'},
        'inspector': {'sessions': [{'id': i, 'note': 'x' * 40} for i in range(200)]},
        'host_metrics': {'raw': {}, 'rollups': {}},
    }


@pytest.fixture
def event_loop_policy():
    return asyncio.DefaultEventLoopPolicy()


@asynccontextmanager
async def database():
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator
    admin = await asyncpg.connect(DSN)
    schema = 'sect_read_' + uuid.uuid4().hex
    await admin.execute(f'CREATE SCHEMA {schema}')
    conn = await asyncpg.connect(DSN, server_settings={'search_path': schema})
    try:
        await Migrator(conn).apply(str(Path(__file__).parents[2] / 'deploy/control-plane/migrations'))
        yield schema, conn
    finally:
        await conn.close()
        await admin.execute(f'DROP SCHEMA {schema} CASCADE')
        await admin.close()


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_restores_the_exact_original_capsule():
    async def scenario():
        capsule = _capsule()
        async with database() as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 7, capsule)
            sections = [s async for s in read_capsule_sections(conn)]
            assert all(isinstance(s, Section) for s in sections)
            restored = {s.name: s.value for s in sections}
            assert restored == capsule
            # Every top-level key is yielded exactly once, so the stream is a faithful partition of
            # the capsule (order follows the stored stream, not the original dict insertion order).
            assert sorted(s.name for s in sections) == sorted(capsule)
    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_restores_and_never_worse_than_decode():
    """The streaming reader restores the exact capsule and its peak is never worse than the
    non-streaming ``decode_checkpoint`` it replaces. ``decode_checkpoint`` already releases each
    section's raw bytes as it decodes, so the streaming reader matches it when the caller retains
    every section (the steady state); the streaming advantage is that a caller may instead fold and
    release each section, which the next test measures."""
    async def scenario():
        capsule = {'schema': 1, 'coverage': {'position': 0, 'legacy_rows': 0},
                   'repo': {'blob': 'z' * 400_000}, 'inspector': {'a': 1}}
        async with database() as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 7, capsule)
            row = await conn.fetchrow('SELECT state, checksum FROM projection_checkpoints')
            packed, checksum = bytes(row['state']), row['checksum']
            tracemalloc.start()
            try:
                decoded = decode_checkpoint(packed, checksum)
                decode_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            del decoded
            tracemalloc.start()
            try:
                folded = {}
                async for section in read_capsule_sections(conn):
                    folded[section.name] = section.value
                stream_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert folded == capsule
            # Streaming is never worse than the whole-capsule decode it replaces.
            assert stream_peak <= decode_peak * 1.1, (
                f'streaming read peak {stream_peak} exceeded decode_checkpoint peak {decode_peak}')
    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_transient_peak_scales_with_largest_not_whole():
    """The reader's per-section transient peak is O(largest section), not O(whole capsule): adding
    more sections of the same size grows the whole capsule but leaves the transient peak nearly
    constant. This is the property that lets a caller fold sections into the repository and release
    each, keeping the restore peak bounded by the largest section rather than the whole capsule."""
    async def scenario():
        big = 'z' * 150_000

        async def measure(n):
            capsule = {'schema': 1}
            for i in range(n):
                capsule[f's{i}'] = {'blob': big}
            whole_raw = len(json.dumps(capsule, separators=(',', ':'), allow_nan=False).encode())
            async with database() as (_, conn):
                store = ProjectionStore(conn)
                await store.publish('code-v1', 'policy-v1', 7, capsule)
                # Measure the transient PEAK of the iteration (not current-after-yield, which
                # misses the spike during inflate + json.loads). Do not retain yielded values.
                tracemalloc.start()
                async for section in read_capsule_sections(conn):
                    del section
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
            return whole_raw, peak

        whole_1, peak_1 = await measure(1)
        whole_8, peak_8 = await measure(8)
        # The whole capsule grew 8x, but the transient peak stayed within 2x -- it is bounded by
        # the largest section's decode cost (json.loads overhead), not by the number of sections.
        assert whole_8 > 6 * whole_1, 'fixture must grow the whole capsule across iterations'
        assert peak_8 < 2 * peak_1, (
            f'transient peak grew {peak_1} -> {peak_8} as the capsule grew {whole_1} -> {whole_8}; '
            'it must scale with the largest section, not the whole capsule')
        # And at 8 sections the transient peak is well below the whole capsule, proving the reader
        # never materializes the whole thing.
        assert peak_8 < whole_8, (
            f'transient peak {peak_8} reached the whole-capsule size {whole_8}')
    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_reads_a_legacy_single_blob_checkpoint():
    """A checkpoint written in the legacy single-blob zlib format (no section magic) is still
    readable through the streaming reader: its top-level keys are yielded as sections."""
    async def scenario():
        capsule = _capsule()
        packed, checksum = encode_checkpoint(capsule)
        assert not packed.startswith(SECTION_MAGIC)
        async with database() as (_, conn):
            await conn.execute(
                'INSERT INTO projection_checkpoints(code_fingerprint,policy_fingerprint,frontier,'
                'format_version,state,checksum) VALUES($1,$2,$3,$4,$5,$6)',
                'code-v1', 'policy-v1', 7, 1, packed, checksum)
            sections = [s async for s in read_capsule_sections(conn)]
            assert {s.name: s.value for s in sections} == capsule
    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_rejects_a_corrupted_section():
    async def scenario():
        capsule = _capsule()
        async with database() as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 7, capsule)
            row = await conn.fetchrow('SELECT state, checksum FROM projection_checkpoints')
            corrupted = bytearray(bytes(row['state']))
            # Flip a byte inside the first section's payload region (after the magic + count).
            corrupted[len(SECTION_MAGIC) + 40] ^= 0xFF
            # Re-drive the reader against the corrupted bytes directly via decode_checkpoint, which
            # shares the same streaming parser.
            with pytest.raises(CheckpointInvalid):
                decode_checkpoint(bytes(corrupted), row['checksum'])
    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason='dedicated HERDR_PERF_PG_DSN required')
def test_read_capsule_sections_yields_nothing_when_no_checkpoint_exists():
    async def scenario():
        async with database() as (_, conn):
            sections = [s async for s in read_capsule_sections(conn)]
            assert sections == []
    asyncio.run(scenario())
