"""Private JSON projection checkpoints and a commit-fenced replay frontier.

The raw event table remains authoritative. A position is assigned under the
writer's transaction lock, never by a column default evaluated before that lock.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import struct
import tempfile
import time
import weakref
import zlib
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any, BinaryIO, NamedTuple

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
FENCE_NAMESPACE = 1213355076
MAX_CHECKPOINT_BYTES = 1024 * 1024 * 1024
# Prefix of a sectioned capsule stream. A legacy single-blob checkpoint is raw zlib and starts
# with a 0x78 zlib header byte, so the two formats can never be confused.
SECTION_MAGIC = b'HERDRSECT1'
CHECKPOINT_CHUNK_BYTES = 256 * 1024
# Retention. An identity is (code_fingerprint, policy_fingerprint, format_version): the publisher keeps its
# newest few. During an upgrade or after a switch another release's checkpoint is the only thing that spares
# it a full replay, so its newest one survives too, for a bounded time and for a bounded number of identities,
# because every surviving frontier pins projection_event_changes.
CHECKPOINTS_PER_IDENTITY = 4
FOREIGN_CHECKPOINT_TTL_SECONDS = 48 * 3600
FOREIGN_IDENTITIES_KEPT = 2


class Section(NamedTuple):
    """One decoded top-level section of a projection capsule, as yielded by the streaming reader.

    ``name`` is the capsule's top-level key (for example ``repo``, ``coverage``, ``inspector``) and
    ``value`` its decoded JSON value. The streaming reader yields one of these per section so a
    caller can fold each into the repository state and release it before the next is decoded, which
    keeps the read peak near the largest section instead of the whole capsule."""

    name: str
    value: Any


class CheckpointInvalid(ValueError):
    pass


class SnapshotChanged(CheckpointInvalid):
    pass


def encode_checkpoint(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(raw) > MAX_CHECKPOINT_BYTES:
        raise CheckpointInvalid(
            f'projection checkpoint exceeds the decoded byte limit ({len(raw)} > {MAX_CHECKPOINT_BYTES} bytes)')
    return zlib.compress(raw, level=3), hashlib.sha256(raw).hexdigest()


def section_checksum(data):
    """SHA-256 (hex) of one section's compressed bytes. Stored beside the section and folded into
    the stream manifest, so a reader can verify any single section without decoding the others."""
    return hashlib.sha256(data).hexdigest()


def _dump_section(value, name='?'):
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, TypeError) as exc:
        raise CheckpointInvalid('projection checkpoint section is not JSON serializable') from exc
    if len(raw) > MAX_CHECKPOINT_BYTES:
        raise CheckpointInvalid(
            f'projection checkpoint section {name!r} exceeds the decoded byte limit '
            f'({len(raw)} > {MAX_CHECKPOINT_BYTES} bytes)')
    return raw


def _serialized_section_len(name, raw):
    """Bytes this section contributes to the legacy whole-capsule JSON serialization: the
    JSON-quoted key, the ``:`` separator, and the value's raw bytes. Summing this over every
    section plus the outer ``{}`` and the inter-member commas reproduces exactly
    ``len(json.dumps(capsule))`` -- the size the legacy single-blob encoder bounded -- without ever
    materializing the whole-capsule blob.

    The key is serialized with ``ensure_ascii=False`` to match the legacy encoder and the section
    values (``_dump_section``); the default ``ensure_ascii=True`` would escape non-ASCII keys to
    backslash-u sequences and overcount them, wrongly rejecting valid checkpoints near the limit."""
    return len(json.dumps(name, ensure_ascii=False).encode('utf-8')) + 1 + len(raw)


def _inflate_bounded(packed):
    decoder = zlib.decompressobj()
    # Bound both the output allocation and the unconsumed input copied by
    # zlib. A single decompress call can reserve several times the raw size.
    raw = bytearray()
    for start in range(0, len(packed), CHECKPOINT_CHUNK_BYTES):
        chunk = packed[start:start + CHECKPOINT_CHUNK_BYTES]
        while chunk:
            limit = min(CHECKPOINT_CHUNK_BYTES, MAX_CHECKPOINT_BYTES + 1 - len(raw))
            raw.extend(decoder.decompress(chunk, limit))
            if len(raw) > MAX_CHECKPOINT_BYTES or decoder.unused_data:
                raise CheckpointInvalid('invalid checkpoint compression or size')
            chunk = decoder.unconsumed_tail
    if not decoder.eof:
        raise CheckpointInvalid('invalid checkpoint compression or size')
    return raw


def encode_capsule_sections(capsule):
    """Encode a capsule into a sectioned stream: one zlib section per top-level key, each carrying
    its own SHA-256 over the compressed bytes, plus a manifest digest over every section name and
    checksum. The capsule is never serialized as a single JSON blob; each section is dumped and
    compressed on its own. The returned stream occupies its compressed size, with temporary
    encoding memory bounded by the largest section. Returns ``(stream, manifest_checksum)``.

    This replaces the old encode-then-verify-decode self-check: the per-section checksums and the
    manifest are computed and stored here (write-time checksum), and a reader verifies them on read
    instead of decoding the entire capsule back just to prove the encode worked."""
    if not isinstance(capsule, dict):
        raise CheckpointInvalid('projection checkpoint must be a JSON object')
    # Enforce the reader's schema contract before persistence: a checkpoint whose schema is not
    # exactly FORMAT_VERSION (an int) is rejected here, so it can never overwrite a valid
    # checkpoint at the same frontier only to be refused on read. (bool is an int subclass, so
    # the type check must exclude it explicitly.)
    schema = capsule.get('schema')
    if type(schema) is not int or schema != FORMAT_VERSION:
        raise CheckpointInvalid('incompatible projection checkpoint format')
    names = sorted(capsule)
    stream = io.BytesIO()
    section_count = struct.pack('<I', len(names))
    stream.write(SECTION_MAGIC)
    stream.write(section_count)
    manifest_hash = hashlib.sha256(section_count)
    # Bound the decoded size exactly as the legacy single-blob encoder did: it limited
    # len(json.dumps(capsule)), which is the outer {} plus each member's "key":value plus the
    # commas between members. Accumulate that length section by section (see _serialized_section_len)
    # so an oversized key, value, or the framing itself cannot slip past the limit, without ever
    # materializing the whole-capsule blob.
    total_raw = 2  # the outer { and }
    for index, name in enumerate(names):
        raw = _dump_section(capsule[name], name)
        log.info('projection checkpoint section %r decoded_bytes=%d', name, len(raw))
        total_raw += _serialized_section_len(name, raw)
        if index < len(names) - 1:
            total_raw += 1  # the comma between members
        if total_raw > MAX_CHECKPOINT_BYTES:
            raise CheckpointInvalid(
                f'projection checkpoint exceeds the decoded byte limit '
                f'({total_raw} > {MAX_CHECKPOINT_BYTES} bytes, at section {name!r})')
        packed = zlib.compress(raw, level=3)
        del raw
        checksum = section_checksum(packed).encode('ascii')
        name_b = name.encode('utf-8')
        name_length = struct.pack('<I', len(name_b))
        stream.write(name_length)
        stream.write(name_b)
        stream.write(struct.pack('<I', len(packed)))
        stream.write(packed)
        stream.write(checksum)
        del packed
        # The section count, length-prefixed names and checksums use the existing wire format.
        manifest_hash.update(name_length)
        manifest_hash.update(name_b)
        manifest_hash.update(checksum)
    manifest = manifest_hash.hexdigest()
    stream.write(manifest.encode('ascii'))
    return stream.getvalue(), manifest


def write_capsule_sections(conn, capsule):
    """Public sectioned-capsule writer (shared contract with the sectioned read issue).

    Encodes ``capsule`` one section per top-level key with a per-section SHA-256 and a manifest,
    checking serializability and the decoded-size budget at write time instead of decoding the
    result back. Returns the manifest digest -- the value stored in the checkpoint row's
    ``checksum`` column.

    ``conn`` is the connection the caller persists the stream on. It is required by the shared
    contract (for symmetry with ``read_capsule_sections(conn)`` and future streaming writes), but
    this writer is pure encoding: the control-plane DB layer is async-only, so a synchronous writer
    cannot issue I/O here. Persistence itself is ``ProjectionStore.publish``'s job."""
    if conn is None:
        raise CheckpointInvalid('a connection is required to write capsule sections')
    _stream, manifest = encode_capsule_sections(capsule)
    return manifest


class _CheckpointFile:
    """A disk-backed byte sequence for a checkpoint copied from Postgres."""

    def __init__(self, file: BinaryIO, size: int):
        self.file = file
        self.size = size
        weakref.finalize(self, file.close)

    def __len__(self) -> int:
        return self.size

    def __getitem__(self, span: slice) -> bytes:
        start, end, _ = span.indices(self.size)
        self.file.seek(start)
        return self.file.read(max(0, end - start))

    def close(self) -> None:
        self.file.close()


async def _spool_checkpoint(conn, checkpoint_id=None):
    """Copy a single snapshot of the stored bytes in bounded chunks."""
    file = tempfile.TemporaryFile()
    checksum = None
    size = 0
    try:
        async with conn.transaction():
            chunks = conn.cursor(
                """
                WITH candidate AS MATERIALIZED (
                    SELECT state, checksum FROM projection_checkpoints
                    WHERE $1::bigint IS NULL OR checkpoint_id = $1
                    ORDER BY created_at DESC, checkpoint_id DESC LIMIT 1
                )
                SELECT chunk_start, substring(state FROM chunk_start FOR $2::int) AS chunk, checksum
                FROM candidate
                CROSS JOIN LATERAL generate_series(1, greatest(octet_length(state), 1), $2::int) AS chunk_start
                """,
                checkpoint_id, CHECKPOINT_CHUNK_BYTES, prefetch=1,
            )
            async for row in chunks:
                checksum = row['checksum']
                file.seek(row['chunk_start'] - 1)
                file.write(row['chunk'])
                size = max(size, file.tell())
        if checksum is not None:
            return _CheckpointFile(file, size), checksum
    except BaseException:
        file.close()
        raise
    file.close()
    return None


def _section_frames(stream, checksum):
    """Verify the section framing and manifest before decoding any section."""
    if stream[:len(SECTION_MAGIC)] != SECTION_MAGIC:
        raise CheckpointInvalid('invalid projection checkpoint format')
    try:
        offset = len(SECTION_MAGIC)
        (count,) = struct.unpack('<I', stream[offset:offset + 4])
        offset += 4
        # Pre-pass: walk every section frame (cheap, no inflate) to verify per-section checksums
        # and locate the schema section, then inflate+decode+validate ONLY the schema section.
        # This runs before the first yield, so an incompatible schema is rejected before any
        # section is handed to a streaming consumer that might fold it into repository state.
        # Store only (name, packed_offset, packed_len, stored_offset) per section -- NOT the packed
        # bytes themselves -- so the pre-pass does not retain a copy of the entire compressed
        # capsule. The streaming pass re-slices each section from the original stream.
        frames = []  # (name, packed_offset, packed_len, stored_offset) per section, in stream order
        schema_offset = None
        seen_names = set()
        scan = offset
        manifest_start = len(stream) - 64
        manifest_hash = hashlib.sha256(struct.pack('<I', count))
        for _ in range(count):
            (name_len,) = struct.unpack('<I', stream[scan:scan + 4])
            scan += 4
            if scan + name_len + 4 > manifest_start:
                raise CheckpointInvalid('invalid projection checkpoint frame')
            name = stream[scan:scan + name_len]
            scan += name_len
            (packed_len,) = struct.unpack('<I', stream[scan:scan + 4])
            scan += 4
            packed_offset = scan
            stored_offset = scan + packed_len
            scan += packed_len + 64
            if scan > manifest_start:
                raise CheckpointInvalid('invalid projection checkpoint frame')
            # Reject duplicate section names: the writer produces each key once (dict), so a
            # duplicate is corruption. Without this, a stream with two 'schema' sections could
            # have the pre-pass validate one while the streaming pass yields the other.
            if name in seen_names:
                raise CheckpointInvalid('projection checkpoint has duplicate section names')
            seen_names.add(name)
            section_hash = hashlib.sha256()
            for start in range(packed_offset, stored_offset, CHECKPOINT_CHUNK_BYTES):
                section_hash.update(stream[start:min(start + CHECKPOINT_CHUNK_BYTES, stored_offset)])
            stored_checksum = stream[stored_offset:scan]
            if section_hash.hexdigest().encode('ascii') != stored_checksum:
                raise CheckpointInvalid('projection checkpoint section checksum mismatch')
            manifest_hash.update(struct.pack('<I', name_len))
            manifest_hash.update(name)
            manifest_hash.update(stored_checksum)
            frames.append((name, packed_offset, packed_len, stored_offset))
            if name == b'schema':
                schema_offset = packed_offset
        if schema_offset is None:
            raise CheckpointInvalid('incompatible projection checkpoint format')
        # Verify the manifest BEFORE yielding any section AND before decoding the schema section.
        # The pre-pass already has every name and per-section checksum, so a corrupted name,
        # checksum, or stale database checksum is caught before any decoding happens. This is the
        # integrity guarantee the post-yield check could not provide: a corrupted name would
        # otherwise be yielded and applied first, and a stale database checksum would otherwise
        # permit expensive (or unbounded) decoding of an unverified schema section.
        # The manifest must be exactly the final 64 bytes; trailing bytes are corruption.
        if scan + 64 != len(stream):
            raise CheckpointInvalid('invalid projection checkpoint frame')
        stored_manifest = stream[scan:scan + 64]
        manifest = manifest_hash.hexdigest().encode('ascii')
        if manifest != stored_manifest:
            raise CheckpointInvalid('projection checkpoint section manifest mismatch')
        if checksum is not None and manifest != checksum.encode('ascii'):
            raise CheckpointInvalid('projection checkpoint checksum mismatch')
        # Now that the manifest and DB checksum are verified, decode the (tiny) schema section.
        schema_packed_len = next(plen for (n, _, plen, _) in frames if n == b'schema')
        schema_value = json.loads(_inflate_bounded(stream[schema_offset:schema_offset + schema_packed_len]))
        if type(schema_value) is not int or schema_value != FORMAT_VERSION:
            raise CheckpointInvalid('incompatible projection checkpoint format')
        return frames
    except CheckpointInvalid:
        raise
    except RecursionError as exc:
        # Deeply nested JSON raises RecursionError, which is not a subclass of ValueError.
        # Translate it to CheckpointInvalid so the recovery candidate loop catches it and can
        # fall back to an earlier checkpoint instead of aborting.
        raise CheckpointInvalid('invalid projection checkpoint') from exc
    except (struct.error, IndexError, ValueError, TypeError, zlib.error, UnicodeError) as exc:
        raise CheckpointInvalid('invalid projection checkpoint') from exc


def _iter_sections(stream, checksum=None, *, frames=None):
    """Decode verified frames in order without retaining previous sections."""
    if frames is None:
        frames = _section_frames(stream, checksum)
    count = len(frames)
    try:
        total_raw = 2  # the outer { and }, mirroring the writer
        value = None
        for index, (name, packed_offset, packed_len, stored_offset) in enumerate(frames):
            # Release the previous section's decoded value before inflating and parsing the next,
            # so the generator frame never holds two decoded sections at once. Without this the
            # previous Section's value stays live through the next json.loads, doubling the peak.
            value = None
            packed = stream[packed_offset:packed_offset + packed_len]
            raw = _inflate_bounded(packed)
            # Mirror the writer's budget accounting exactly: the legacy-equivalent serialized
            # length (quoted key + ':' + value, plus the inter-member commas and outer braces), so
            # a stored stream that would have exceeded the limit on write is rejected on read too.
            name_str = name.decode('utf-8')
            total_raw += _serialized_section_len(name_str, raw)
            if index < count - 1:
                total_raw += 1
            if total_raw > MAX_CHECKPOINT_BYTES:
                raise CheckpointInvalid(
                    f'projection checkpoint exceeds the decoded byte limit '
                    f'({total_raw} > {MAX_CHECKPOINT_BYTES} bytes, at section {name_str!r})')
            # Deserialize immediately and drop the raw bytes: the section's compressed form is no
            # longer needed once it is a Python object, and the inflated copy is dropped as soon as
            # it is an object, so peak memory does not accumulate one inflated copy per section.
            value = json.loads(raw)
            del raw
            del packed
            yield Section(name_str, value)
    except (ValueError, TypeError, zlib.error, RecursionError) as exc:
        if isinstance(exc, CheckpointInvalid):
            raise
        raise CheckpointInvalid('invalid projection checkpoint') from exc


class _SectionedCheckpoint(Mapping[str, Any]):
    """A validated checkpoint that decodes its sections on demand."""

    def __init__(self, packed: _CheckpointFile, checksum: str):
        frames = _section_frames(packed, checksum)
        self._packed = packed
        # Validate decoded sizes and JSON before recovery can accept this candidate.
        for section in _iter_sections(packed, frames=frames):
            del section
        self._frames = {name.decode('utf-8'): (offset, size) for name, offset, size, _ in frames}

    def __getitem__(self, name: str) -> Any:
        offset, size = self._frames[name]
        try:
            return json.loads(_inflate_bounded(self._packed[offset:offset + size]))
        except RecursionError as exc:
            raise CheckpointInvalid('invalid projection checkpoint') from exc

    def __iter__(self):
        return iter(self._frames)

    def __len__(self) -> int:
        return len(self._frames)


async def open_checkpoint(conn, checkpoint_id: int) -> Mapping[str, Any]:
    """Open a checkpoint for selective reads, with support for legacy blobs."""
    spooled = await _spool_checkpoint(conn, checkpoint_id)
    if spooled is None:
        raise CheckpointInvalid('projection checkpoint disappeared')
    stream, checksum = spooled
    try:
        if stream[:len(SECTION_MAGIC)] == SECTION_MAGIC:
            return _SectionedCheckpoint(stream, checksum)
        value = decode_checkpoint(stream[:], checksum)
    except BaseException:
        stream.close()
        raise
    stream.close()
    return value


def _parse_section_stream(stream, checksum=None):
    """Verify and decode a sectioned stream into ``(capsule, manifest)``. Thin collector over
    ``_iter_sections``: it folds every yielded section into one dict and returns the computed
    manifest. Raises ``CheckpointInvalid`` on any corruption or truncation. When ``checksum`` is
    given it is forwarded to ``_iter_sections`` so the manifest is verified against the stored
    digest BEFORE any section is decoded, preventing json.loads on a deeply nested section when
    the database checksum is stale (which could raise RecursionError and bypass recovery)."""
    value = {}
    for section in _iter_sections(stream, checksum):
        value[section.name] = section.value
    # The iterator verified these final bytes against every frame and the database checksum.
    return value, stream[-64:].decode('ascii')


def decode_checkpoint(packed, checksum):
    """Decode a stored checkpoint. Accepts the legacy single-blob zlib format and the newer
    sectioned format (one checksummed section per top-level key). ``checksum`` is the blob's
    SHA-256 for the legacy format and the section manifest digest for the sectioned format."""
    packed = bytes(packed)
    if packed.startswith(SECTION_MAGIC):
        value, manifest = _parse_section_stream(packed, checksum)
        if manifest != checksum:
            raise CheckpointInvalid('projection checkpoint checksum mismatch')
        if (not isinstance(value, dict) or type(value.get('schema')) is not int
                or value['schema'] != FORMAT_VERSION):
            raise CheckpointInvalid('incompatible projection checkpoint format')
        return value
    try:
        raw = _inflate_bounded(packed)
        if hashlib.sha256(raw).hexdigest() != checksum:
            raise CheckpointInvalid('projection checkpoint checksum mismatch')
        value = json.loads(raw)
        if (not isinstance(value, dict) or type(value.get('schema')) is not int
                or value['schema'] != FORMAT_VERSION):
            raise CheckpointInvalid('incompatible projection checkpoint format')
        return value
    except RecursionError as exc:
        raise CheckpointInvalid('invalid projection checkpoint') from exc
    except (ValueError, TypeError, zlib.error, UnicodeError) as exc:
        raise CheckpointInvalid('invalid projection checkpoint') from exc


async def read_capsule_sections(conn):
    """Stream the newest projection checkpoint's sections, verifying each as it is produced.

    The shared-contract streaming reader for the sectioned capsule format. It reads the most recent
    ``projection_checkpoints`` row and yields one ``Section`` per top-level capsule key, in stream
    order, so a caller can fold each section into the repository state and release it before the
    next is decoded -- keeping the read peak near the largest section instead of materializing the
    whole capsule. Per-section SHA-256 checksums and the decoded-size budget are enforced as each
    section is yielded, and the stream manifest (binding section count and every checksum) is
    verified BEFORE the first section is yielded, along with the database checksum; any corruption
    raises ``CheckpointInvalid``.

    A legacy single-blob checkpoint (no section magic) is still readable: it is inflated, checksum
    verified, and its top-level keys yielded as sections, so callers need not branch on format.
    Returns no sections when no checkpoint has been published yet.
    """
    spooled = await _spool_checkpoint(conn)
    if spooled is None:
        return
    stream, checksum = spooled
    try:
        if stream[:len(SECTION_MAGIC)] == SECTION_MAGIC:
            for section in _iter_sections(stream, checksum):
                yield section
                del section
        else:
            for name, value in decode_checkpoint(stream[:], checksum).items():
                yield Section(name, value)
    finally:
        stream.close()


class ProjectionStore:
    def __init__(self, conn, *, fence_timeout=5):
        self.conn = conn
        self.fence_timeout = fence_timeout

    async def ensure_indexes(self):
        """Explicit preparation only; never called by read-only web startup."""
        if self.conn.is_in_transaction():
            raise RuntimeError('concurrent checkpoint index preparation requires autocommit')
        if await self.conn.fetchval("SELECT relkind = 'p' FROM pg_class WHERE oid = to_regclass('fabric_events')"):
            return  # partitioned journal: CONCURRENTLY is unsupported and migration 0053 built this index already
        valid = await self.conn.fetchval("SELECT indisvalid AND indisready FROM pg_index "
            "WHERE indexrelid=to_regclass('idx_fabric_events_projection_position')")
        if valid is False:
            await self.conn.execute('DROP INDEX CONCURRENTLY idx_fabric_events_projection_position')
        await self.conn.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fabric_events_projection_position '
            'ON fabric_events(projection_position) WHERE projection_position IS NOT NULL')

    @asynccontextmanager
    async def publisher(self, wait=0.0, poll=0.25):
        """One materializer per database schema; readers never take this lock.

        ``wait`` bounds how long (seconds) to keep retrying a held lock before
        giving up; the default of zero fails at once, as the worker's refresh does.
        """
        conn = self.conn
        key = await conn.fetchval("SELECT hashtext(current_schema() || '.projection_checkpoints')")
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            acquired = await conn.fetchval('SELECT pg_try_advisory_lock($1::int,$2::int)',
                                           FENCE_NAMESPACE, key)
            if acquired:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CheckpointInvalid('another projection checkpoint materializer is active'
                                        + await self._lock_holder(key))
            await asyncio.sleep(min(poll, remaining))
        try:
            yield
        finally:
            if not conn.is_closed():
                await conn.execute('SELECT pg_advisory_unlock($1::int,$2::int)', FENCE_NAMESPACE, key)

    async def _lock_holder(self, key):
        """Name the session holding the materializer lock, so an abort says who to look at."""
        try:
            rows = await self.conn.fetch(
                "SELECT a.pid, a.client_addr::text AS addr, a.application_name AS app, a.state, "
                "extract(epoch FROM now() - a.state_change)::int AS idle_seconds, left(a.query, 80) AS query "
                "FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                "WHERE l.locktype = 'advisory' AND l.classid = $1::int::oid AND l.objid = $2::int::oid "
                "AND l.granted AND a.pid <> pg_backend_pid()",
                FENCE_NAMESPACE, key)
        except Exception:  # diagnostics must never mask the real refusal
            return ""
        return "".join(
            f" (held by pid {r['pid']} addr {r['addr'] or 'local'} app {r['app'] or '-'} "
            f"state {r['state']} for {r['idle_seconds']}s: {r['query']!r})" for r in rows)

    async def available(self):
        return bool(await self.conn.fetchval(
            "SELECT to_regclass('projection_checkpoints') IS NOT NULL "
            "AND to_regclass('projection_event_changes') IS NOT NULL "
            "AND to_regclass('projection_checkpoint_control') IS NOT NULL "
            "AND EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('fabric_events') "
            "AND attname='projection_position' AND NOT attisdropped) "
            "AND (SELECT count(*) FROM pg_trigger WHERE tgrelid=to_regclass('fabric_events') "
            "AND tgname IN ('projection_position_before_write','projection_change_after_write',"
            "'projection_change_after_truncate') AND tgenabled IN ('O','A'))=3 "
            "AND EXISTS(SELECT 1 FROM pg_sequences WHERE schemaname=current_schema() "
            "AND sequencename='projection_position_seq' AND cache_size=1) "
            "AND EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass('fabric_events') "
            "AND tgname='fabric_event_recovery_instance' AND tgenabled IN ('O','A'))"))

    @asynccontextmanager
    async def snapshot(self):
        """Fence writers briefly, then fold an unlocked repeatable-read view."""
        conn = self.conn
        if conn.is_in_transaction():
            raise RuntimeError('checkpoint fence must precede the snapshot transaction')
        key = await conn.fetchval("SELECT hashtext(current_schema() || '.fabric_events')")
        locked = False
        transaction = None
        try:
            try:
                await asyncio.wait_for(conn.execute('SELECT pg_advisory_lock($1::int,$2::int)',
                                                    FENCE_NAMESPACE,key),self.fence_timeout)
            except BaseException:
                # Cancellation can race acquisition. Closing the session is the
                # only unconditional proof that no exclusive fence remains held.
                await conn.close()
                raise
            locked = True
            transaction = conn.transaction(isolation='repeatable_read', readonly=True)
            await transaction.start()
            frontier = await conn.fetchval('SELECT GREATEST(replay_floor,COALESCE((SELECT max(position) FROM projection_event_changes),0)) '
                                           'FROM projection_checkpoint_control WHERE singleton')
            await conn.execute('SELECT pg_advisory_unlock($1::int,$2::int)', FENCE_NAMESPACE, key)
            locked = False
            legacy = await conn.fetchval('SELECT legacy_rows FROM projection_checkpoint_control WHERE singleton')
            if legacy is None:
                # Bootstrap outside the DDL lock and writer fence. The RR view
                # is exact; publication reconciles intervening legacy deletions.
                legacy = await conn.fetchval('SELECT count(*) FROM fabric_events WHERE projection_position IS NULL')
            floor = await conn.fetchval('SELECT replay_floor FROM projection_checkpoint_control WHERE singleton')
            yield {'position': int(frontier), 'legacy_rows': int(legacy), 'replay_floor': int(floor)}
            await transaction.commit()
            transaction = None
            structural = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM projection_event_changes WHERE operation='T' AND position>$1)",frontier)
            if structural:
                raise SnapshotChanged('history was truncated during snapshot capture')
        finally:
            if transaction is not None and not conn.is_closed():
                await transaction.rollback()
            if locked and not conn.is_closed():
                await conn.execute('SELECT pg_advisory_unlock($1::int,$2::int)', FENCE_NAMESPACE, key)

    async def changes_after(self, frontier, through=None):
        return [dict(row) for row in await self.conn.fetch(
            'SELECT * FROM projection_event_changes WHERE position>$1 AND ($2::bigint IS NULL OR position<=$2) ORDER BY position',
            frontier, through)]

    async def candidates(self, code, policy, *, include_state=True):
        columns = '*' if include_state else 'checkpoint_id, frontier, checksum'
        return [dict(row) for row in await self.conn.fetch(
            f'SELECT {columns} FROM projection_checkpoints WHERE code_fingerprint=$1 AND policy_fingerprint=$2 '
            'AND format_version=$3 ORDER BY frontier DESC, checkpoint_id DESC LIMIT $4',
            code, policy, FORMAT_VERSION, CHECKPOINTS_PER_IDENTITY)]

    async def publish(self, code, policy, frontier, value):
        # Sectioned encode with per-section checksums; no decode-after-encode self-check. The
        # reader (decode_checkpoint) verifies the checksums when the checkpoint is read back.
        packed, checksum = encode_capsule_sections(value)
        async with self.conn.transaction():
            legacy = await self.conn.fetchval('SELECT legacy_rows FROM projection_checkpoint_control WHERE singleton FOR UPDATE')
            if legacy is None and isinstance(value.get('coverage'), dict):
                removed = await self.conn.fetchval("SELECT count(*) FROM projection_event_changes "
                    "WHERE position>$1 AND operation IN ('D','U') AND had_position IS NULL", frontier)
                await self.conn.execute('UPDATE projection_checkpoint_control SET legacy_rows=$1 WHERE singleton',
                                        value['coverage']['legacy_rows'] - removed)
            await self.conn.execute(
                'INSERT INTO projection_checkpoints(code_fingerprint,policy_fingerprint,frontier,format_version,state,checksum) '
                'VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(code_fingerprint,policy_fingerprint,frontier) '
                'DO UPDATE SET state=EXCLUDED.state,checksum=EXCLUDED.checksum,created_at=now()',
                code, policy, frontier, FORMAT_VERSION, packed, checksum)
            # Retain independent earlier valid candidates for corruption, and other releases' newest for
            # upgrade and rollback.
            await self.conn.execute(
                'DELETE FROM projection_checkpoints WHERE checkpoint_id NOT IN ('
                '(SELECT checkpoint_id FROM projection_checkpoints '
                'WHERE code_fingerprint=$1 AND policy_fingerprint=$2 AND format_version=$3 '
                'ORDER BY created_at DESC,checkpoint_id DESC LIMIT $4) '
                'UNION ALL '
                '(SELECT checkpoint_id FROM '
                '(SELECT DISTINCT ON (code_fingerprint,policy_fingerprint,format_version) checkpoint_id,created_at '
                'FROM projection_checkpoints '
                'WHERE (code_fingerprint,policy_fingerprint,format_version) IS DISTINCT FROM ($1,$2,$3) '
                'ORDER BY code_fingerprint,policy_fingerprint,format_version,created_at DESC,checkpoint_id DESC'
                ') AS foreign_newest WHERE created_at > now() - make_interval(secs => $5) '
                'ORDER BY created_at DESC,checkpoint_id DESC LIMIT $6))',
                code, policy, FORMAT_VERSION, CHECKPOINTS_PER_IDENTITY, FOREIGN_CHECKPOINT_TTL_SECONDS,
                FOREIGN_IDENTITIES_KEPT)
            floor = await self.conn.fetchval('SELECT min(frontier) FROM projection_checkpoints')
            if floor is not None:
                await self.conn.execute('DELETE FROM projection_event_changes WHERE position<=$1', floor)
                await self.conn.execute('UPDATE projection_checkpoint_control SET replay_floor=GREATEST(replay_floor,$1) WHERE singleton', floor)
        return {'frontier': frontier, 'compressed_bytes': len(packed), 'checksum': checksum}
