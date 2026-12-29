"""Complete replay of ``fabric_events`` with bounded memory.

A complete replay used to read every row into one list: the whole journal, 97% of it ``inspector`` detail the repository
never keeps (it folds them into a bounded store), so a 21M-row journal grew the prewarm to 139 GiB. This module streams
the journal inside the caller's repeatable-read snapshot instead:

* one pass in position order feeds the source-continuity ledger row by row, counts rows, and keeps only the
  non-inspector rows the reducers need. Inspector rows come out of that pass without their payload, except the
  preferences;
* inspector rows are never held. The stored inspector snapshot seeds the store when it still matches the log (it is the
  only cover of rows ``inspector_archive`` moved to ``fabric_events_archive``); the rows above its watermark, or every
  row of the journal and the archive when there is no usable snapshot, go through
  :func:`inspector_snapshot.hydrate_in_key_order`: a key-only pass records each row's replay-order key as packed numbers
  (28 bytes a row), then the rows are fetched ``batch`` at a time in key order and hydrated.

What stays resident is the retained non-inspector rows, the packed inspector keys, and one batch. The result is the
same capsule a list-based replay produces; ``tests/control_plane/test_projection_streaming_replay.py`` compares them.
"""
from __future__ import annotations

import json
import logging
import os
import resource
import sys
import time

from .bridge import _rebuild_events
from .fabric_compaction import _quote
from .inspector import SnapshotStale
from .inspector_snapshot import (
    _VALID,
    _source,
    archived_inspector_count,
    decode,
    hydrate_in_key_order,
    refuse_clock_dependent,
)

log = logging.getLogger(__name__)

BATCH = 5000
PROGRESS_ROWS = 500_000
PROGRESS_SECONDS = 30.0
ORDER = '(projection_position IS NOT NULL),projection_position NULLS FIRST,ingest_timestamp,sequence,event_id'
_JOURNAL_COLUMNS = ("SELECT a.attname FROM pg_attribute a WHERE a.attrelid = 'fabric_events'::regclass "
                    "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum")
# An inspector row's payload is only read in the batch pass, except the preferences. The ledger skips a row without
# source/source_sequence and reads only the content hash of the envelope of the others, so that is all this pass takes: a row
# the ledger skips does not even have its payload detoasted.
_LEAN_PAYLOAD = ("CASE WHEN entity_type = 'inspector' AND event_type IS DISTINCT FROM 'inspector.preferences' "
                 "THEN CASE WHEN source IS NOT NULL AND source_sequence IS NOT NULL THEN jsonb_build_object("
                 "'_envelope', jsonb_build_object('content_sha256', payload->'_envelope'->'content_sha256')) END "
                 "ELSE payload END AS payload")
# Sessions in the order the list-based replay first met them: its rows were sorted by (ingest, sequence, event_id).
_FIRST_SEEN = ("SELECT entity_id FROM (SELECT DISTINCT ON (entity_id) entity_id, ingest_timestamp, sequence, event_id "
               "FROM {source} WHERE {valid} AND {settled} ORDER BY entity_id, ingest_timestamp, sequence, event_id) f "
               "ORDER BY ingest_timestamp, sequence, event_id")


def rss_bytes() -> int:
    """Current resident set size where the platform reports it, else the peak."""
    try:
        with open('/proc/self/statm') as handle:
            return int(handle.read().split()[1]) * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, IndexError):
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == 'darwin' else peak * 1024


def decode_row(row) -> dict:
    item = dict(row)
    for field in ('payload', 'actor', 'evidence_refs'):
        if isinstance(item.get(field), str):
            item[field] = json.loads(item[field])
    return item


class Progress:
    """One log line every ``PROGRESS_ROWS`` rows or ``PROGRESS_SECONDS``, whichever comes first, so a long replay is visible."""

    def __init__(self, phase_total=None, *, clock=time.monotonic):
        self._clock = clock
        self._start = self._last_time = clock()
        self._last_rows = 0
        self.rows = 0
        self.phase = 'replay'
        self.total = phase_total

    def start(self, phase, total=None):
        self.phase, self.total, self.rows, self._last_rows = phase, total, 0, 0
        self._last_time = self._clock()
        log.info('checkpoint replay phase=%s starting rss_mb=%d', phase, rss_bytes() >> 20)

    def tick(self, count=1):
        self.rows += count
        now = self._clock()
        if self.rows - self._last_rows >= PROGRESS_ROWS or now - self._last_time >= PROGRESS_SECONDS:
            self._last_rows, self._last_time = self.rows, now
            of = f'/{self.total}' if self.total else ''
            log.info('checkpoint replay phase=%s rows=%d%s elapsed_s=%.0f rss_mb=%d',
                     self.phase, self.rows, of, now - self._start, rss_bytes() >> 20)


async def _journal_sql(conn) -> str:
    names = [r['attname'] for r in await conn.fetch(_JOURNAL_COLUMNS)]
    columns = ', '.join(_LEAN_PAYLOAD if name == 'payload' else _quote(name) for name in names)
    return f'SELECT {columns} FROM fabric_events ORDER BY {ORDER}'


async def _stored_snapshot(conn, *, tables=False):
    """The inspector snapshot row when the log below its watermark is still the one it consumed, else None.

    Same test as a boot's: the live rows at or below the watermark plus the archived ones are the snapshot's count."""
    try:
        async with conn.transaction():         # a savepoint: a missing table must not abort the replay's snapshot transaction
            row = await conn.fetchrow('SELECT schema_version, fingerprint, watermark, event_count, body '
                                      'FROM inspector_snapshots WHERE id = 1')
            if row is None:
                return None
            from .inspector_snapshot import matches_basis, table_count
            if not matches_basis(row, tables):
                return None
            watermark = int(row['watermark'])
            if tables:
                return dict(row) if await table_count(conn, watermark) == int(row['event_count']) else None
            covered = await conn.fetchval(f'SELECT count(*) FROM fabric_events WHERE {_VALID} AND sequence <= $1', watermark)
            archived = await archived_inspector_count(conn, watermark)
            if int(covered) + archived != int(row['event_count']):
                log.warning('inspector snapshot ignored: the log below its watermark is not the one it consumed')
                return None
            return dict(row)
    except Exception as exc:  # noqa: BLE001 - an optimisation; never block a replay
        log.warning('inspector snapshot unavailable (%s); replaying every inspector event', type(exc).__name__)
        return None


async def _hydrate_inspector(conn, make_inspector, progress: Progress, batch: int, snapshots: bool, tables: bool = False):
    """The inspector store a complete replay ends with, and the rows it consumed.

    With a usable snapshot the store is loaded from it and only the rows above its watermark are hydrated, the way a boot
    does. Any doubt (other limits, a delta that orders before it) starts over from the selected source.
    Table mode requires verified detail coverage and includes journal preferences and ledger receipts."""
    if tables:
        from .inspector_snapshot import require_table_coverage
        await require_table_coverage(conn)
    snapshot = await _stored_snapshot(conn, tables=tables) if snapshots else None
    if snapshot is not None:
        store = make_inspector()
        try:
            watermark = int(snapshot['watermark'])
            state = decode(snapshot['body'])
            if state.get('watermark') != watermark or state.get('count') != int(snapshot['event_count']):
                raise SnapshotStale('snapshot row and body disagree')
            store.load_state(state)
            refuse_clock_dependent(store)                 # before the delta: nothing is hydrated for a snapshot we will drop
            await _hydrate(conn, store, progress, batch, watermark, store.hydrate_delta, tables=tables)
            refuse_clock_dependent(store)                 # the delta may add a preference or an eviction of its own
            log.info('boot inspector replay: snapshot (%d events)', store.replay_count)
            return store
        except (SnapshotStale, OSError, EOFError, ValueError, TypeError, KeyError) as exc:
            log.warning('stored inspector snapshot ignored: %s; replaying every inspector event', exc)
    store = make_inspector()
    await _hydrate(conn, store, progress, batch, -1, store.hydrate, tables=tables)
    return store


async def _hydrate(conn, store, progress: Progress, batch: int, above: int, apply, *, tables=False) -> None:
    """Hydrate ``store`` with the inspector rows above fabric sequence ``above``, in ``InspectorStore.hydrate`` order.

    Rows that tie on the replay key keep the order the list-based replay gave them: the session that appeared first in the
    journal first, then the row's fabric sequence."""
    from .inspector_snapshot import TABLE_SOURCE
    source = TABLE_SOURCE if tables else await _source(conn, True)
    settled = 'sequence > $3'
    first_seen = _FIRST_SEEN.format(source=source, valid=_VALID, settled=settled.replace('$3', '$1'))
    groups = {r['entity_id']: rank for rank, r in enumerate(await conn.fetch(first_seen, above))}
    await hydrate_in_key_order(conn, store, source=source, settled=settled, arg=above, page=batch, apply=apply,
                               groups=groups, progress=progress)


async def stream_complete_replay(conn, make_inspector, make_ledger, *, batch: int | None = None,
                                 snapshots: bool = False, tables: bool = False) -> dict:
    """Read the whole journal inside the caller's snapshot.

    Returns ``rows`` (every non-inspector row, still to be sorted by the caller), ``ledger`` (a hydrated source ledger),
    ``inspector`` (an exported checkpoint of the hydrated store) and ``preferences`` (the global inspector preference
    events), plus ``raw_rows`` and ``public_rows`` over the whole journal. ``snapshots`` lets the stored inspector snapshot
    stand in for the rows it consumed."""
    from .projection_recovery import feed_visible
    batch = batch or BATCH
    progress = Progress()
    ledger = make_ledger()
    ledger.clear_replay()
    rows, preferences, raw_rows, public_rows = [], [], 0, 0
    progress.start('journal')
    async for record in conn.cursor(await _journal_sql(conn), prefetch=batch):
        row = decode_row(record)
        raw_rows += 1
        public_rows += bool(feed_visible(row))
        ledger.replay_row(row)
        if row.get('entity_type') == 'inspector':
            payload = row.get('payload')
            if (row.get('event_type') == 'inspector.preferences' and isinstance(payload, dict)
                    and payload.get('scope') == 'global'):
                preferences.append(row)
        else:
            rows.append(row)
        progress.tick()
    store = await _hydrate_inspector(conn, make_inspector, progress, batch, snapshots, tables)
    # The list-based replay folded rows sorted by (ingest, sequence, event_id, actor); preferences keep that order.
    preferences.sort(key=lambda row: (row['ingest_timestamp'].isoformat(), row['sequence'], row['event_id'],
                                      str((row.get('actor') or {}).get('id') or '')))
    streams, _ = _rebuild_events(preferences)
    log.info('checkpoint replay journal rows=%d retained_rows=%d inspector_rows=%d elapsed_s=%.0f rss_mb=%d',
             raw_rows, len(rows), store.replay_count, time.monotonic() - progress._start, rss_bytes() >> 20)
    return dict(rows=rows, ledger=ledger, inspector=store.export_checkpoint(),
                preferences=[row for stream in streams.values() for row in stream],
                raw_rows=raw_rows, public_rows=public_rows, inspector_rows=store.replay_count)
