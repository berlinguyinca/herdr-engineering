"""Sectioned capsule read (#1041): the streaming reader yields one verified section at a time.

Covers ``read_capsule_sections(conn)`` -- the shared-contract streaming reader that pairs with
``write_capsule_sections``. The reader must (1) restore the exact original capsule, (2) verify every
section's checksum and the manifest, (3) keep the read peak near the largest section instead of
materializing the whole capsule, and (4) stay readable for the legacy single-blob format.
"""
import asyncio
import hashlib
import json
import os
import struct
import tracemalloc
import uuid
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from herdr_engineering.control_plane.projection_store import (
    SECTION_MAGIC,
    CheckpointInvalid,
    ProjectionStore,
    Section,
    _iter_sections,
    decode_checkpoint,
    encode_capsule_sections,
    encode_checkpoint,
    read_capsule_sections,
    section_checksum,
)

DSN = os.environ.get('HERDR_PERF_PG_DSN')


@pytest.fixture
def pg_dsn(tmp_path_factory):
    """Provide a database DSN: use HERDR_PERF_PG_DSN if set, otherwise a private throwaway Postgres."""
    pytest.importorskip('asyncpg')
    if DSN:
        yield DSN
        return
    from tests.control_plane._private_pg import private_postgres
    migrations_dir = Path(__file__).parents[2] / 'deploy/control-plane/migrations'
    # Create a minimal fabric_events table, then apply the projection_checkpoints migration
    fabric_sql = tmp_path_factory.mktemp('pg') / 'fabric.sql'
    fabric_sql.write_text('''
CREATE TABLE fabric_events (
  event_id text PRIMARY KEY,
  entity_type text NOT NULL,
  entity_id text NOT NULL,
  envelope jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
''')
    projection_migration = migrations_dir / '0046_projection_checkpoints.sql'
    with private_postgres(fabric_sql, projection_migration) as dsn:
        if dsn is None:
            pytest.skip('no postgres binaries')
        yield dsn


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
async def database(dsn):
    """Create a temporary schema, apply migrations, yield (schema_name, conn)."""
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator
    admin = await asyncpg.connect(dsn)
    schema = 'sect_read_' + uuid.uuid4().hex
    await admin.execute(f'CREATE SCHEMA {schema}')
    conn = await asyncpg.connect(dsn, server_settings={'search_path': schema})
    try:
        await Migrator(conn).apply(str(Path(__file__).parents[2] / 'deploy/control-plane/migrations'))
        yield schema, conn
    finally:
        await conn.close()
        await admin.execute(f'DROP SCHEMA {schema} CASCADE')
        await admin.close()


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_restores_the_exact_original_capsule(pg_dsn):
    async def scenario():
        capsule = _capsule()
        async with database(pg_dsn) as (_, conn):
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


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_restores_and_never_worse_than_decode(pg_dsn):
    """The streaming reader restores the exact capsule and its peak is never worse than the
    non-streaming ``decode_checkpoint`` it replaces. ``decode_checkpoint`` already releases each
    section's raw bytes as it decodes, so the streaming reader matches it when the caller retains
    every section (the steady state); the streaming advantage is that a caller may instead fold and
    release each section, which the next test measures."""
    async def scenario():
        capsule = {'schema': 1, 'coverage': {'position': 0, 'legacy_rows': 0},
                   'repo': {'blob': 'z' * 400_000}, 'inspector': {'a': 1}}
        async with database(pg_dsn) as (_, conn):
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


def test_iter_sections_transient_peak_scales_with_largest_not_whole():
    """The sectioned reader's per-section transient peak is O(largest section), not O(whole capsule):
    adding more sections of the same size grows the whole capsule but leaves the transient peak
    nearly constant. This is the property that lets a caller fold sections into the repository and
    release each, keeping the restore peak bounded by the largest section rather than the whole
    capsule. Measured on the sync ``_iter_sections`` parser (which the async reader wraps), using
    incompressible (random hex) sections so the compressed-capsule retention the pre-pass once
    introduced would be visible -- the pre-pass now stores offsets, not packed slices, so the peak
    stays flat regardless of section count."""
    import secrets

    def hex_section(n):
        return {'blob': secrets.token_hex(n // 2)}

    def measure(n):
        capsule = {'schema': 1}
        for i in range(n):
            capsule[f's{i}'] = hex_section(150_000)
        whole_raw = len(json.dumps(capsule, separators=(',', ':'), allow_nan=False).encode())
        packed, checksum = encode_capsule_sections(capsule)
        tracemalloc.start()
        for section in _iter_sections(packed, checksum):
            del section
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        return whole_raw, peak

    whole_1, peak_1 = measure(1)
    whole_8, peak_8 = measure(8)
    whole_32, peak_32 = measure(32)
    # The whole capsule grew 32x, but the transient peak stayed within 1.5x -- it is bounded by
    # the largest section's decode cost (inflate + json.loads overhead), not by the section count.
    assert whole_32 > 20 * whole_1, 'fixture must grow the whole capsule across iterations'
    assert peak_32 < 1.5 * peak_1, (
        f'transient peak grew {peak_1} -> {peak_32} as the capsule grew {whole_1} -> {whole_32}; '
        'it must scale with the largest section, not the whole capsule')
    # And at 32 sections the transient peak is well below the whole capsule, proving the reader
    # never materializes the whole thing.
    assert peak_32 < whole_32, (
        f'transient peak {peak_32} reached the whole-capsule size {whole_32}')


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_reads_a_legacy_single_blob_checkpoint(pg_dsn):
    """A checkpoint written in the legacy single-blob zlib format (no section magic) is still
    readable through the streaming reader: its top-level keys are yielded as sections."""
    async def scenario():
        capsule = _capsule()
        packed, checksum = encode_checkpoint(capsule)
        assert not packed.startswith(SECTION_MAGIC)
        async with database(pg_dsn) as (_, conn):
            await conn.execute(
                'INSERT INTO projection_checkpoints(code_fingerprint,policy_fingerprint,frontier,'
                'format_version,state,checksum) VALUES($1,$2,$3,$4,$5,$6)',
                'code-v1', 'policy-v1', 7, 1, packed, checksum)
            sections = [s async for s in read_capsule_sections(conn)]
            assert {s.name: s.value for s in sections} == capsule
    asyncio.run(scenario())


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_rejects_a_corrupted_section(pg_dsn):
    async def scenario():
        capsule = _capsule()
        async with database(pg_dsn) as (_, conn):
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


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_rejects_integrity_failures_before_first_yield(pg_dsn):
    """Integrity failures -- corrupted section names, mismatched stored checksums, duplicate names,
    incompatible schemas -- are rejected BEFORE the first section is yielded, so a streaming consumer
    never folds corrupted or incompatible state into the repository. These tests drive the public
    ``read_capsule_sections`` reader (via a real DB row) and assert that the very first iteration
    raises, rather than yielding a section and raising on exhaustion."""
    async def scenario():
        capsule = _capsule()
        async with database(pg_dsn) as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 7, capsule)
            row = await conn.fetchrow('SELECT state, checksum FROM projection_checkpoints')
            valid_state = bytes(row['state'])
            valid_checksum = row['checksum']

            async def first_iter_raises(state, checksum, n):
                """Insert a corrupted checkpoint with a unique frontier and assert the first
                iteration raises. Each call uses a distinct frontier so the unique constraint
                on (code_fingerprint, policy_fingerprint, frontier) is not violated."""
                await conn.execute(
                    'INSERT INTO projection_checkpoints(code_fingerprint,policy_fingerprint,'
                    'frontier,format_version,state,checksum) VALUES($1,$2,$3,$4,$5,$6)',
                    'code-v1', 'policy-v1', n, 1, state, checksum)
                try:
                    await read_capsule_sections(conn).__anext__()
                    return None  # no raise
                except CheckpointInvalid:
                    return True  # raised as expected

            # 1. Corrupted section name: replace one byte in the name with a different valid
            #    ASCII character, so the name remains valid UTF-8 but differs from the manifest.
            #    XOR 0xFF produced invalid UTF-8 (0x9c), which raised UnicodeDecodeError and
            #    masked a missing manifest check. Using a valid substitution ('c'->'b') ensures
            #    the test only passes if manifest verification actually fires before the yield.
            #    Stream layout: MAGIC (10 bytes) + count (4) + name_len (4) + name...
            #    so the first name starts at offset len(SECTION_MAGIC) + 8 = 18.
            corrupted_name = bytearray(valid_state)
            # Offset 18 is the first byte of the first section's name ('coverage' -> 'baverage')
            corrupted_name[len(SECTION_MAGIC) + 8] = ord('b')  # was ord('c'), valid ASCII
            assert await first_iter_raises(bytes(corrupted_name), valid_checksum, 100), (
                'corrupted name not rejected before first yield')

            # 2. Mismatched stored checksum: valid stream, wrong checksum in DB.
            assert await first_iter_raises(valid_state, 'a' * 64, 101), (
                'stale checksum not rejected before first yield')

            # 3. Duplicate section names: build a stream with two sections sharing a name.
            #    The manifest is VALID (computed over the actual names+checksums) and the DB
            #    checksum matches, so the test only passes if duplicate-name detection fires.
            def build_valid_stream(sections):
                """Build a sectioned stream with a valid 64-byte hex manifest."""
                names = list(sections)
                chunks = [SECTION_MAGIC, struct.pack('<I', len(names))]
                manifest_parts = []
                for name in names:
                    raw = json.dumps(sections[name], separators=(',', ':'),
                                     ensure_ascii=False).encode()
                    packed = zlib.compress(raw, level=3)
                    cs = section_checksum(packed).encode('ascii')
                    nb = name.encode()
                    chunks.append(struct.pack('<I', len(nb)) + nb
                                  + struct.pack('<I', len(packed)) + packed + cs)
                    manifest_parts.append(struct.pack('<I', len(nb)) + nb + cs)
                manifest = hashlib.sha256(
                    struct.pack('<I', len(names)) + b''.join(manifest_parts)
                ).hexdigest().encode('ascii')
                chunks.append(manifest)
                return b''.join(chunks), manifest.decode('ascii')

            # Duplicate 'dup' name with a VALID manifest and matching DB checksum.
            # If duplicate detection is removed, the manifest verifies and the stream is accepted.
            dup_sections = [('schema', 1), ('dup', 1), ('dup', 2)]
            dup_chunks = [SECTION_MAGIC, struct.pack('<I', 3)]
            manifest_parts = []
            for name, val in dup_sections:
                raw = json.dumps(val, separators=(',', ':')).encode()
                packed = zlib.compress(raw, level=3)
                cs = section_checksum(packed).encode('ascii')
                nb = name.encode()
                dup_chunks.append(struct.pack('<I', len(nb)) + nb
                                  + struct.pack('<I', len(packed)) + packed + cs)
                manifest_parts.append(struct.pack('<I', len(nb)) + nb + cs)
            dup_manifest = hashlib.sha256(
                struct.pack('<I', 3) + b''.join(manifest_parts)).hexdigest().encode('ascii')
            dup_chunks.append(dup_manifest)
            dup_stream = b''.join(dup_chunks)
            assert await first_iter_raises(dup_stream, dup_manifest.decode('ascii'), 102), (
                'duplicate names not rejected before first yield')

            # 4. Incompatible schema: a sectioned stream whose schema value is wrong (999).
            #    Place an ordinary section ('coverage') BEFORE 'schema' so the test exercises
            #    pre-validation: without schema validation, 'coverage' would be yielded first.
            #    The manifest is VALID and the DB checksum matches, so the test only passes
            #    if schema validation fires before the first yield.
            bad_sections = [('coverage', {'position': 0}), ('schema', 999)]
            bad_packed, bad_manifest = build_valid_stream(dict(bad_sections))
            assert await first_iter_raises(bad_packed, bad_manifest, 103), (
                'incompatible schema not rejected before first yield')

            # 5. RecursionError translation: probe the actual JSON decoder with a deeply nested
            #    fixture, then require the decoder to match the probe. This tests the exception
            #    translation without mocks or Python version assumptions: independently probe
            #    json.loads on the deep payload to learn whether THIS runtime accepts it or raises
            #    RecursionError, then require decode_checkpoint to succeed when the probe succeeds
            #    and raise CheckpointInvalid when the probe raises RecursionError. A regression that
            #    rejects valid deep checkpoints (or fails for an unrelated framing/checksum reason)
            #    cannot pass, because the expected outcome is tied to the probe. Tested on both the
            #    sectioned and legacy paths.
            depth = 100_000
            deep_raw = ('[' * depth + '1' + ']' * depth).encode('ascii')
            # Probe the runtime: does json.loads accept this deep payload or raise RecursionError?
            deep_accepted = True
            try:
                json.loads(deep_raw)
            except RecursionError:
                deep_accepted = False
            # Sectioned path: a valid stream with a deeply nested 'repo' section.
            nested_chunks = [SECTION_MAGIC, struct.pack('<I', 2)]
            nested_manifest_parts = []
            for name, raw in [(b'schema', b'1'), (b'repo', deep_raw)]:
                packed = zlib.compress(raw, level=3)
                cs = section_checksum(packed).encode('ascii')
                nested_chunks.append(struct.pack('<I', len(name)) + name
                                     + struct.pack('<I', len(packed)) + packed + cs)
                nested_manifest_parts.append(struct.pack('<I', len(name)) + name + cs)
            nested_manifest = hashlib.sha256(
                struct.pack('<I', 2) + b''.join(nested_manifest_parts)
            ).hexdigest().encode('ascii')
            nested_chunks.append(nested_manifest)
            nested_stream = b''.join(nested_chunks)
            nested_checksum = nested_manifest.decode('ascii')
            # Require the sectioned decoder to match the probe: success when accepted,
            # CheckpointInvalid when the probe raised RecursionError.
            if deep_accepted:
                result = decode_checkpoint(nested_stream, nested_checksum)
                assert isinstance(result, dict) and result.get('schema') == 1, (
                    'sectioned: runtime accepts deep nesting but decoder rejected it')
            else:
                try:
                    decode_checkpoint(nested_stream, nested_checksum)
                    raise AssertionError(
                        'sectioned: runtime raises RecursionError but decoder accepted it')
                except CheckpointInvalid:
                    pass  # expected: RecursionError translated to CheckpointInvalid
                except RecursionError:
                    raise AssertionError(
                        'sectioned: RecursionError not translated to CheckpointInvalid')
            # Legacy path: a single-blob checkpoint whose JSON body has a deeply nested 'repo'
            # value. Build the raw JSON bytes directly (never json.loads the deep structure, which
            # would raise RecursionError on the test's own runtime), compress, and checksum so the
            # blob is valid and reaches the decoder's json.loads. Probe json.loads(legacy_raw)
            # independently to determine whether THIS runtime accepts the legacy payload, then
            # require decode_checkpoint to match.
            legacy_raw = b'{"schema":1,"repo":' + deep_raw + b'}'
            legacy_packed = zlib.compress(legacy_raw, level=3)
            legacy_checksum = hashlib.sha256(legacy_raw).hexdigest()
            assert not legacy_packed.startswith(SECTION_MAGIC)
            # Probe the runtime: does json.loads accept this legacy payload or raise RecursionError?
            legacy_accepted = True
            try:
                json.loads(legacy_raw)
            except RecursionError:
                legacy_accepted = False
            # Require the legacy decoder to match the legacy probe.
            if legacy_accepted:
                result = decode_checkpoint(legacy_packed, legacy_checksum)
                assert isinstance(result, dict) and result.get('schema') == 1, (
                    'legacy: runtime accepts deep nesting but decoder rejected it')
            else:
                try:
                    decode_checkpoint(legacy_packed, legacy_checksum)
                    raise AssertionError(
                        'legacy: runtime raises RecursionError but decoder accepted it')
                except CheckpointInvalid:
                    pass  # expected: RecursionError translated to CheckpointInvalid
                except RecursionError:
                    raise AssertionError(
                        'legacy: RecursionError not translated to CheckpointInvalid')
    asyncio.run(scenario())


@pytest.mark.usefixtures('pg_dsn')
def test_read_capsule_sections_yields_nothing_when_no_checkpoint_exists(pg_dsn):
    async def scenario():
        async with database(pg_dsn) as (_, conn):
            sections = [s async for s in read_capsule_sections(conn)]
            assert sections == []
    asyncio.run(scenario())


def test_recovery_prepares_only_the_selected_checkpoint_sections(pg_dsn):
    import random
    import string

    from herdr_engineering.control_plane.bridge import PostgresSource
    from herdr_engineering.control_plane.projection_recovery import _read_prepared_once

    async def scenario():
        async with database(pg_dsn) as (_, conn):
            store = ProjectionStore(conn)
            rng = random.Random(1041)
            alphabet = string.ascii_letters + string.digits + "-_~!@#%^&*()+=[]{}:,.?/"
            capsule = {
                'schema': 1,
                'coverage': {'position': 0, 'legacy_rows': 0, 'raw_rows': 0, 'public_rows': 0},
                'repo': {'events': {}},
                **{f'extension_{i}': ''.join(rng.choices(alphabet, k=350_000)) for i in range(16)},
            }
            await store.publish('code-v1', 'policy-v1', 0, capsule)
            stored_size = await conn.fetchval('SELECT octet_length(state) FROM projection_checkpoints')
            source = PostgresSource(conn, run=None, dsn=pg_dsn,
                                    use_checkpoints=True, checkpoint_publish=False)
            size = len(json.dumps(capsule, separators=(',', ':')).encode())
            assert stored_size > size * 0.8
            tracemalloc.start()
            try:
                prepared = await _read_prepared_once(source, 'code-v1', 'policy-v1')
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert prepared['checkpoint']['repo'] == capsule['repo']
            assert peak < size / 2, (peak, size)
            del prepared
            tracemalloc.start()
            try:
                names = set()
                async for section in read_capsule_sections(conn):
                    names.add(section.name)
                    del section
                public_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert names == capsule.keys()
            assert public_peak < size / 2, (public_peak, size)
            invalid = bytearray(await conn.fetchval('SELECT state FROM projection_checkpoints'))
            name_size_offset = len(SECTION_MAGIC) + 4
            name_size = struct.unpack_from('<I', invalid, name_size_offset)[0]
            payload_size_offset = name_size_offset + 4 + name_size
            payload_offset = payload_size_offset + 4
            struct.pack_into('<I', invalid, payload_size_offset, len(invalid) - payload_offset - 128)
            await conn.execute('UPDATE projection_checkpoints SET state=$1', bytes(invalid))
            tracemalloc.start()
            try:
                with pytest.raises(CheckpointInvalid):
                    await anext(read_capsule_sections(conn))
                corrupt_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert corrupt_peak < size / 2, (corrupt_peak, size)

    asyncio.run(scenario())


def test_postgres_checkpoint_restore_preserves_owned_projections(pg_dsn):
    from herdr_engineering.control_plane.bridge import PostgresSource
    from herdr_engineering.control_plane.projection_checkpoint import (
        CORE_FIELDS,
        capture_projection,
        restore_projection,
    )
    from herdr_engineering.control_plane.projection_recovery import _read_prepared_once
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    async def scenario():
        reference = ControlPlaneRepo()
        reference.upsert_session('session-one', name='Ada')
        reference.inspector.ingest('session-one', {
            'kind': 'message', 'role': 'assistant', 'text': 'Recovered inspector message',
            'message_id': 'message-one',
        })
        for index in range(350):
            session_id = f'recovery-session-{index}'
            reference.upsert_session(session_id, name=f'Agent {index}', summary=f"{index}: " + "plan " * 450)
            reference.inspector.ingest(session_id, {
                'kind': 'message', 'role': 'assistant', 'text': f'{index}: ' + 'work ' * 450,
                'message_id': f'message-{index}',
            })
        exported = reference.export_state(include_history=False)
        coverage = {'position': 0, 'legacy_rows': 0, 'raw_rows': 0, 'public_rows': 0}
        capsule = capture_projection(reference, {name: exported[name] for name in CORE_FIELDS},
                                     coverage=coverage)
        async with database(pg_dsn) as (_, conn):
            await ProjectionStore(conn).publish('code-v1', 'policy-v1', 0, capsule)
            source = PostgresSource(conn, run=None, dsn=pg_dsn,
                                    use_checkpoints=True, checkpoint_publish=False)
            tracemalloc.start()
            try:
                result = await _read_prepared_once(source, 'code-v1', 'policy-v1')
                restored = ControlPlaneRepo()
                restore_projection(restored, result['checkpoint'], full_streams=result['full_streams'],
                                   tail_rows=result['tail_rows'], fold_removed=result['fold_removed'],
                                   structured=result['structured'], coverage=result['coverage'])
                del result
                steady, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert peak <= steady * 1.5, (peak, steady)
            assert len(restored.list_sessions()) == 351
            assert restored.list_sessions() == reference.list_sessions()
            assert restored.inspector.export_checkpoint() == reference.inspector.export_checkpoint()

    asyncio.run(scenario())


def test_on_demand_decode_translates_recursion_failure(pg_dsn):
    import sys

    from herdr_engineering.control_plane.projection_store import open_checkpoint

    async def scenario():
        async with database(pg_dsn) as (_, conn):
            value = []
            for _ in range(150):
                value = [value]
            await ProjectionStore(conn).publish('code-v1', 'policy-v1', 0, {'schema': 1, 'repo': value})
            checkpoint_id = await conn.fetchval('SELECT checkpoint_id FROM projection_checkpoints')
            checkpoint = await open_checkpoint(conn, checkpoint_id)
            previous_limit = sys.getrecursionlimit()
            try:
                sys.setrecursionlimit(100)
                try:
                    json.loads('[' * 150 + '[]' + ']' * 150)
                except RecursionError:
                    with pytest.raises(CheckpointInvalid, match='invalid projection checkpoint'):
                        checkpoint['repo']
                else:
                    assert isinstance(checkpoint['repo'], list)
            finally:
                sys.setrecursionlimit(previous_limit)

    asyncio.run(scenario())


def test_inflate_crosses_input_and_output_boundaries_without_accepting_trailing_data():
    from herdr_engineering.control_plane.projection_store import (
        CHECKPOINT_CHUNK_BYTES,
        CheckpointInvalid,
        _inflate_bounded,
    )

    raw = os.urandom(CHECKPOINT_CHUNK_BYTES + 1) + b'a' * (3 * CHECKPOINT_CHUNK_BYTES)
    packed = zlib.compress(raw)
    assert len(packed) > CHECKPOINT_CHUNK_BYTES
    assert _inflate_bounded(packed) == raw
    for invalid in (packed[:-1], packed + b'extra', packed + packed):
        with pytest.raises(CheckpointInvalid):
            _inflate_bounded(invalid)
