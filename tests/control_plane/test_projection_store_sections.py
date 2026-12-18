"""Sectioned capsule write (#1040): one checksummed section per top-level key, no verify decode.

Covers the shared-contract writer (``write_capsule_sections`` / ``section_checksum``), the
sectioned stream format that ``ProjectionStore.publish`` now stores, the retained reader for the
legacy single-blob format, corruption rejection, and a ``tracemalloc`` bound showing the writer
never holds the whole capsule as one JSON blob.
"""
import asyncio
import json
import os
import struct
import tracemalloc
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from herdr_engineering.control_plane.projection_store import (
    SECTION_MAGIC,
    CheckpointInvalid,
    ProjectionStore,
    decode_checkpoint,
    encode_capsule_sections,
    encode_checkpoint,
    section_checksum,
    write_capsule_sections,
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
        'inspector': {
            'sessions': [
                {'id': f'session-{i}', 'last_ingest': None, 'status': 'healthy', 'rows': i * 3}
                for i in range(400)
            ],
            'services': {'count': 400, 'by_status': {'healthy': 400}},
        },
    }


def test_sectioned_round_trip_reconstructs_the_capsule():
    capsule = _capsule()
    stream, manifest = encode_capsule_sections(capsule)
    assert stream.startswith(SECTION_MAGIC)
    # The writer's contract return value is the manifest digest stored in the row's checksum.
    assert write_capsule_sections(object(), capsule) == manifest
    assert decode_checkpoint(stream, manifest) == capsule


def test_section_checksum_is_stable_sha256_of_the_section_bytes():
    import hashlib
    data = b'{"schema":1}'
    assert section_checksum(data) == hashlib.sha256(data).hexdigest()
    assert section_checksum(data) == section_checksum(data)
    assert section_checksum(b'other') != section_checksum(data)


def test_old_single_blob_format_is_still_readable():
    """The legacy reader must keep working: a single-blob checkpoint round-trips unchanged."""
    capsule = _capsule()
    packed, checksum = encode_checkpoint(capsule)
    assert not packed.startswith(SECTION_MAGIC), 'legacy blobs are raw zlib, never sectioned'
    assert decode_checkpoint(packed, checksum) == capsule
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(packed, '0' * 64)


def _frame_offsets(stream):
    """Walk a sectioned stream and return (packed_offset, packed_len, checksum_offset) per section."""
    offset = len(SECTION_MAGIC)
    (count,) = struct.unpack_from('<I', stream, offset)
    offset += 4
    spans = []
    for _ in range(count):
        (name_len,) = struct.unpack_from('<I', stream, offset)
        offset += 4 + name_len
        (packed_len,) = struct.unpack_from('<I', stream, offset)
        offset += 4
        packed_offset = offset
        offset += packed_len
        checksum_offset = offset
        offset += 64
        spans.append((packed_offset, packed_len, checksum_offset))
    return spans


@pytest.mark.parametrize('target', ['section', 'manifest'])
def test_corrupted_section_or_manifest_is_rejected(target):
    capsule = _capsule()
    stream, manifest = encode_capsule_sections(capsule)
    corrupted = bytearray(stream)
    if target == 'section':
        # Flip a byte inside the largest section's compressed payload; the section either fails to
        # inflate or inflates to bytes whose checksum no longer matches. Both are rejection.
        spans = _frame_offsets(bytes(stream))
        packed_offset, packed_len, _ = max(spans, key=lambda s: s[1])
        corrupted[packed_offset + packed_len // 2] ^= 0xFF
    else:
        corrupted[-1] ^= 0xFF  # the trailing manifest digest
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(bytes(corrupted), manifest)


def test_wrong_checksum_for_a_sectioned_stream_is_rejected():
    capsule = _capsule()
    stream, _manifest = encode_capsule_sections(capsule)
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(stream, 'f' * 64)


@pytest.mark.parametrize('bad', [
    {'schema': True},          # bool is an int subclass; must not pass as schema 1
    {'schema': '1'},           # non-int
    {'schema': 1.0},           # float, not int
    {'schema': 999},           # wrong version
    {'no_schema': 1},          # missing schema
])
def test_encoder_rejects_an_incompatible_schema_before_persistence(bad):
    """The old verify decode rejected a bad schema before it could overwrite a valid checkpoint.
    The sectioned encoder must enforce the same contract at write time, so an incompatible capsule
    is refused here rather than stored and rejected only on read."""
    with pytest.raises(CheckpointInvalid):
        encode_capsule_sections(bad)


def test_trailing_bytes_after_the_manifest_are_rejected():
    """A stream with junk appended after the manifest is corruption; the legacy decoder rejects
    it via unused_data, so the sectioned parser must too (the manifest must be the final 64 bytes)."""
    capsule = _capsule()
    stream, manifest = encode_capsule_sections(capsule)
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(stream + b'junk', manifest)
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(stream[:-1], manifest)  # truncated manifest


def test_oversized_section_name_is_rejected_by_the_decoded_budget(monkeypatch):
    """The decoded-size budget must bound keys as well as values, the way the legacy single-blob
    encoder bounded the whole serialized capsule. A capsule with a small value but a huge section
    name must not slip past the limit just because its value is tiny."""
    from herdr_engineering.control_plane import projection_store

    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 64)
    capsule = {'schema': 1, 'x' * 1000: 0}
    with pytest.raises(CheckpointInvalid):
        encode_capsule_sections(capsule)
    # The legacy encoder rejects the same capsule, so the two formats now agree on the budget.
    with pytest.raises(CheckpointInvalid):
        encode_checkpoint(capsule)


def test_decoded_budget_matches_legacy_exactly_including_json_framing(monkeypatch):
    """The sectioned budget must reproduce the legacy limit exactly, counting the JSON object
    framing (quoted keys, ':' separators, commas, outer braces) and not just raw value bytes.
    A capsule whose legacy serialization exceeds the limit must be rejected by the sectioned
    encoder too, at the same boundary."""
    from herdr_engineering.control_plane import projection_store

    # {'schema':1,'x':'z'*54} serializes to 73 bytes; a 64-byte limit must reject it on both paths.
    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 64)
    capsule = {'schema': 1, 'x': 'z' * 54}
    assert len(json.dumps(capsule, separators=(',', ':'), allow_nan=False).encode()) == 73
    with pytest.raises(CheckpointInvalid):
        encode_capsule_sections(capsule)
    with pytest.raises(CheckpointInvalid):
        encode_checkpoint(capsule)


def test_decoded_budget_matches_legacy_for_non_ascii_keys(monkeypatch):
    """The budget must serialize section names with ensure_ascii=False, matching the legacy encoder
    and the section values. With the default ensure_ascii=True a non-ASCII key is escaped and
    overcounted, so a valid capsule near the limit would be wrongly rejected. Sweep the boundary
    for a non-ASCII key and require the sectioned and legacy decisions to agree at every step."""
    from herdr_engineering.control_plane import projection_store

    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 200)
    for n in range(0, 250):
        capsule = {'schema': 1, 'siché': 'v' * n}
        legacy_len = len(json.dumps(capsule, separators=(',', ':'), ensure_ascii=False,
                                     allow_nan=False).encode())
        legacy_ok = legacy_len <= 200
        try:
            encode_capsule_sections(capsule)
            sectioned_ok = True
        except CheckpointInvalid:
            sectioned_ok = False
        assert legacy_ok == sectioned_ok, (
            f'budget diverges from legacy at value length {n}: '
            f'legacy_len={legacy_len} legacy_ok={legacy_ok} sectioned_ok={sectioned_ok}')
    # And a non-ASCII-keyed capsule round-trips regardless of the budget.
    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 1024 * 1024 * 1024)
    capsule = {'schema': 1, 'siché': 'valeur', '日本': 'テキスト'}
    stream, manifest = encode_capsule_sections(capsule)
    assert decode_checkpoint(stream, manifest) == capsule


def test_manifest_framing_blocks_a_nul_name_collision():
    """The manifest must bind section names unambiguously. A section name containing a NUL and a
    checksum must not be able to absorb a preceding section and forge the same manifest over
    different state (the old name + NUL + checksum framing allowed that)."""
    import zlib

    # Capsule A: three sections {schema, a, b}.
    capsule_a = {'schema': 1, 'a': 1, 'b': 2}
    _stream_a, manifest_a = encode_capsule_sections(capsule_a)

    # Build the adversarial name: 'a' + NUL + the compressed-checksum of section a's value 1 + 'b'.
    raw_a = json.dumps(1, separators=(',', ':'), allow_nan=False).encode()
    packed_a = zlib.compress(raw_a, level=3)
    checksum_a = section_checksum(packed_a).encode('ascii')
    evil_name = ('a' + '\x00' + checksum_a.decode('ascii') + 'b')
    capsule_b = {'schema': 1, evil_name: 2}
    _stream_b, manifest_b = encode_capsule_sections(capsule_b)

    # The manifests must differ; even if they did not, B's stream must not verify under A's manifest.
    assert manifest_a != manifest_b
    with pytest.raises(CheckpointInvalid):
        decode_checkpoint(_stream_b, manifest_a)


def test_peak_allocation_stays_near_the_largest_section_not_the_whole_capsule():
    """The sectioned writer must not hold the whole capsule as one JSON blob.

    A capsule with several sizeable sections: the legacy single-blob encoder's peak scales with the
    *total* capsule size, while the sectioned writer's peak stays below the raw total and within a
    small constant of the largest section, because each section is dumped and compressed on its own
    and freed before the next.

    Bound note: CPython's ``json.dumps`` encoder transiently allocates ~2x its result (an internal
    growth buffer), and the writer assembles the final stream with a single ``bytes.join``, so the
    sectioned peak is a small multiple of the largest section rather than exactly 1x. The meaningful
    guarantee -- and what #1041's streaming read/write will tighten further -- is that the peak stays
    below the whole-capsule raw size and decisively beats the single-blob encoder, instead of scaling
    with the total the way the legacy blob does. Both a compressible and an incompressible capsule are
    checked, so the bound is not an artifact of repetitive test data."""
    sections = {
        f'section_{i}': [
            {'id': j, 'name': f'service-{i}-{j:07d}', 'value': j * 2, 'status': 'healthy', 'tag': 'fleet'}
            for j in range(60_000)
        ]
        for i in range(4)
    }
    capsule = {'schema': 1, **sections}
    largest_raw = max(
        len(json.dumps(v, ensure_ascii=False, separators=(',', ':')).encode()) for v in sections.values())
    total_raw = len(json.dumps(capsule, ensure_ascii=False, separators=(',', ':')).encode())

    tracemalloc.start()
    try:
        encode_capsule_sections(capsule)
        sectioned_peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    tracemalloc.start()
    try:
        encode_checkpoint(capsule)
        single_blob_peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # The sectioned writer never materializes the whole capsule: its peak stays below the raw total
    # (the single-blob writer exceeds the total) and within a small constant of the largest section.
    assert sectioned_peak < total_raw, (
        f'sectioned encode peak {sectioned_peak} reached the whole-capsule size {total_raw}')
    assert sectioned_peak < 3 * largest_raw, (
        f'sectioned encode peak {sectioned_peak} exceeded 3x largest section {largest_raw}')
    # And it decisively beats the legacy single-blob encoder on the same capsule.
    assert sectioned_peak < single_blob_peak / 2, (
        f'sectioned encode peak {sectioned_peak} did not halve the single-blob peak {single_blob_peak}')


def test_sectioned_writer_avoids_a_second_full_copy_for_high_entropy_sections():
    import random
    import string

    rng = random.Random(1040)
    alphabet = string.ascii_letters + string.digits + ''.join(
        character for character in string.punctuation if character not in ('"', chr(92))
    )
    capsule = {'schema': 1, **{
        f'section_{index}': ''.join(rng.choices(alphabet, k=240_000))
        for index in range(16)
    }}

    tracemalloc.start()
    try:
        stream, checksum = encode_capsule_sections(capsule)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    raw_bytes = len(json.dumps(capsule, separators=(',', ':')).encode())
    assert len(stream) > raw_bytes * 0.8
    assert peak < len(stream) * 1.75, (peak, len(stream))
    assert decode_checkpoint(stream, checksum) == capsule


@asynccontextmanager
async def database(dsn):
    import asyncpg

    from herdr_engineering.control_plane.db import Migrator

    admin = await asyncpg.connect(dsn)
    schema = 'sections_' + uuid.uuid4().hex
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
def test_publish_stores_a_sectioned_capsule_with_per_section_checksums(pg_dsn):
    async def scenario():
        capsule = _capsule()
        async with database(pg_dsn) as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 7, capsule)
            row = await conn.fetchrow(
                'SELECT state, checksum FROM projection_checkpoints '
                "WHERE code_fingerprint='code-v1' AND frontier=7")
            state = bytes(row['state'])
            # The stored row is a sectioned stream, not a legacy blob, and its checksum column is
            # the manifest digest the writer returns.
            assert state.startswith(SECTION_MAGIC)
            assert row['checksum'] == write_capsule_sections(conn, capsule)
            # Every section verifies and the capsule reconstructs exactly.
            assert decode_checkpoint(state, row['checksum']) == capsule
            # Each section carries its own sha256, checked against the framed bytes.
            for packed_offset, packed_len, checksum_offset in _frame_offsets(state):
                packed = state[packed_offset:packed_offset + packed_len]
                stored = state[checksum_offset:checksum_offset + 64].decode('ascii')
                assert section_checksum(packed) == stored
    asyncio.run(scenario())


@pytest.mark.usefixtures('pg_dsn')
def test_a_corrupted_stored_section_is_rejected_on_read(pg_dsn):
    async def scenario():
        capsule = _capsule()
        async with database(pg_dsn) as (_, conn):
            store = ProjectionStore(conn)
            await store.publish('code-v1', 'policy-v1', 1, capsule)
            row = await conn.fetchrow(
                'SELECT state, checksum FROM projection_checkpoints '
                "WHERE code_fingerprint='code-v1' AND frontier=1")
            state = bytearray(bytes(row['state']))
            spans = _frame_offsets(bytes(state))
            packed_offset, packed_len, _ = max(spans, key=lambda s: s[1])
            state[packed_offset + packed_len // 2] ^= 0xFF
            with pytest.raises(CheckpointInvalid):
                decode_checkpoint(bytes(state), row['checksum'])
    asyncio.run(scenario())


def test_oversized_section_error_names_section_and_sizes(monkeypatch):
    from herdr_engineering.control_plane import projection_store

    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 64)
    capsule = {'schema': 1, 'repo': 'r' * 100}
    with pytest.raises(CheckpointInvalid) as info:
        encode_capsule_sections(capsule)
    message = str(info.value)
    assert message.startswith('projection checkpoint section')
    assert "'repo'" in message
    assert 'exceeds the decoded byte limit (102 > 64 bytes)' in message


def test_whole_capsule_error_includes_total_size(monkeypatch):
    from herdr_engineering.control_plane import projection_store

    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 64)
    capsule = {'schema': 1, 'a': 'z' * 30, 'b': 'z' * 30}
    with pytest.raises(CheckpointInvalid) as info:
        encode_capsule_sections(capsule)
    message = str(info.value)
    assert message.startswith('projection checkpoint exceeds the decoded byte limit (')
    assert '(76 > 64 bytes, at section' in message


def test_encode_logs_one_info_line_per_section(caplog):
    import logging

    capsule = {'schema': 1, 'repo': {'k': 'v'}, 'inspector': []}
    with caplog.at_level(logging.INFO, logger='herdr_engineering.control_plane.projection_store'):
        encode_capsule_sections(capsule)
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert "projection checkpoint section 'repo' decoded_bytes=9" in lines
    assert "projection checkpoint section 'inspector' decoded_bytes=2" in lines
    assert "projection checkpoint section 'schema' decoded_bytes=1" in lines


def test_prewarm_reason_carries_section_name_and_size(monkeypatch):
    from herdr_engineering.control_plane import projection_recovery, projection_store

    monkeypatch.setattr(projection_store, 'MAX_CHECKPOINT_BYTES', 64)
    with pytest.raises(CheckpointInvalid) as info:
        encode_capsule_sections({'schema': 1, 'coverage': 'c' * 100})
    detail = projection_recovery._rejection_detail(info.value)
    assert "section 'coverage' exceeds the decoded byte limit" in detail
