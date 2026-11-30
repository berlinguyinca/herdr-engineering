"""Complete replay of ``fabric_events`` with bounded memory.

A complete replay used to read every row into one list: the whole journal, 97% of it ``inspector`` detail the repository
never keeps (it folds them into a bounded store), so a 21M-row journal grew the prewarm to 139 GiB. This module streams
the journal inside the caller's repeatable-read snapshot instead:

* one pass in position order feeds the source-continuity ledger row by row, counts rows, and keeps only the
  non-inspector rows the reducers need;
* inspector rows are never held. A key-only pass records each row's replay-order key as packed numbers (28 bytes a row),
  then the rows are fetched ``batch`` at a time in key order and hydrated into a scratch :class:`InspectorStore`.

What stays resident is the retained non-inspector rows, the packed inspector keys, and one batch. The result is the
same capsule a list-based replay produces; ``tests/control_plane/test_projection_streaming_replay.py`` compares them.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import resource
import sys
import time

from .bridge import _rebuild_events
from .inspector_snapshot import _OrderKeys

log = logging.getLogger(__name__)

BATCH = 5000
PROGRESS_ROWS = 500_000
PROGRESS_SECONDS = 30.0
ORDER = '(projection_position IS NOT NULL),projection_position NULLS FIRST,ingest_timestamp,sequence,event_id'
_INSPECTOR = "entity_type = 'inspector' AND entity_id IS NOT NULL AND entity_id <> ''"
_KEY_SQL = (
    "SELECT sequence, source_timestamp, ingest_timestamp, "
    "CASE WHEN jsonb_typeof(payload->'_received_at') = 'number' THEN payload->>'_received_at' END AS ra, "
    "CASE WHEN jsonb_typeof(payload->'_sequence') = 'number' THEN payload->>'_sequence' END AS sq "
    f"FROM fabric_events WHERE {_INSPECTOR} "
    "ORDER BY sequence, event_id, COALESCE(actor->>'id', '')")
_BATCH_SQL = (f"SELECT * FROM fabric_events WHERE {_INSPECTOR} AND sequence = ANY($1::bigint[]) "
              "ORDER BY sequence, event_id, COALESCE(actor->>'id', '')")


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


def _inspector_event(row: dict) -> dict:
    return next(iter(_rebuild_events([row])[0].values()))[0]


async def _hydrate_inspector(conn, store, progress: Progress, batch: int) -> int:
    """Hydrate ``store`` with every inspector row in the order ``InspectorStore.hydrate`` would sort the whole list into.

    Both passes order rows by (fabric sequence, event_id, actor) so a row is identified by its fabric sequence and its
    rank among the rows that share it. The ordering key is the store's own ``_replay_order``: a clamped receive time with
    a timestamp fallback, which SQL cannot reproduce exactly."""
    keys = _OrderKeys(batch)
    progress.start('inspector order keys')
    previous, tie, total = None, 0, 0
    async for r in conn.cursor(_KEY_SQL, prefetch=batch):
        probe = {'sequence': int(r['sequence']), 'source_timestamp': r['source_timestamp'],
                 'ingest_timestamp': r['ingest_timestamp'],
                 'payload': {'_received_at': float(r['ra']) if r['ra'] is not None else None,
                             '_sequence': float(r['sq']) if r['sq'] is not None else None}}
        recv, seq = store._replay_order(probe)
        tie = tie + 1 if probe['sequence'] == previous else 0
        previous = probe['sequence']
        keys.add(recv, float(seq), probe['sequence'], tie)
        total += 1
        progress.tick()
    progress.start('inspector hydrate', total)
    ordered = keys.merged()
    while wanted := [(k[2], k[3]) for k in itertools.islice(ordered, batch)]:
        rows = await conn.fetch(_BATCH_SQL, sorted({w[0] for w in wanted}))
        by_key, previous, tie = {}, None, 0
        for r in rows:
            tie = tie + 1 if r['sequence'] == previous else 0
            previous = r['sequence']
            by_key[(r['sequence'], tie)] = r
        store.hydrate([_inspector_event(decode_row(by_key[w])) for w in wanted if w in by_key])
        progress.tick(len(wanted))
    return total


async def stream_complete_replay(conn, make_inspector, make_ledger, *, batch: int | None = None) -> dict:
    """Read the whole journal inside the caller's snapshot.

    Returns ``rows`` (every non-inspector row, still to be sorted by the caller), ``ledger`` (a hydrated source ledger),
    ``inspector`` (an exported checkpoint of the hydrated store) and ``preferences`` (the global inspector preference
    events), plus ``raw_rows`` and ``public_rows`` over the whole journal."""
    from .projection_recovery import feed_visible
    batch = batch or BATCH
    progress = Progress()
    ledger = make_ledger()
    ledger.clear_replay()
    rows, preferences, raw_rows, public_rows = [], [], 0, 0
    progress.start('journal')
    async for record in conn.cursor(f'SELECT * FROM fabric_events ORDER BY {ORDER}', prefetch=batch):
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
    store = make_inspector()
    hydrated = await _hydrate_inspector(conn, store, progress, batch)
    streams, _ = _rebuild_events(preferences)
    log.info('checkpoint replay journal rows=%d retained_rows=%d inspector_rows=%d elapsed_s=%.0f rss_mb=%d',
             raw_rows, len(rows), hydrated, time.monotonic() - progress._start, rss_bytes() >> 20)
    return dict(rows=rows, ledger=ledger, inspector=store.export_checkpoint(),
                preferences=[row for stream in streams.values() for row in stream],
                raw_rows=raw_rows, public_rows=public_rows, inspector_rows=hydrated)
