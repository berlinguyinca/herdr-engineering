"""Keeps a replay snapshot of the inspector projection, so a boot does not replay every stored inspector event.

A boot used to re-run every durable inspector event through redaction and eviction (about nine minutes for ~780k
events). Here a shadow :class:`InspectorStore`, fed ONLY by ``hydrate``/``hydrate_delta``, is advanced periodically
and written to ``inspector_snapshots``. Feeding it only durable replay is what keeps the snapshot identical to a full
replay: a live store also holds kinds that are deliberately never persisted (reasoning).

The snapshot is an optimisation. The boot checks version, fingerprint, event count and ordering, and replays
everything on any doubt (:func:`apply_to_store`).
"""
from __future__ import annotations

import asyncio
import gzip
import heapq
import itertools
import json
import logging
import time
from array import array

from .bridge import _rebuild_events
from .inspector import InspectorStore, SnapshotStale

log = logging.getLogger(__name__)

_PAGE = 20000
_KEYS = {"enabled", "interval_seconds"}
MIN_INTERVAL_SECONDS = 60
DEFAULT_INTERVAL_SECONDS = 600.0
_COLUMNS = ("event_id, schema_version, source_timestamp, ingest_timestamp, entity_type, entity_id, "
            "session_id, sequence, event_type, payload")
_VALID = "entity_type = 'inspector' AND entity_id IS NOT NULL AND entity_id <> ''"
_LIVE = "fabric_events"
# Restore the journal row shape expected by the replay machinery. Only table
# snapshots carry the prefix, so equal counts cannot cross a mode transition.
# Preferences and redacted v2 ledger receipts stay in the journal. Older
# imports can already have a matching detail row. Replay each key once.
_JOURNAL_ONLY = f"""{_VALID} AND (event_type='inspector.preferences'
    OR (source IS NOT NULL AND source_sequence IS NOT NULL))
    AND NOT EXISTS (SELECT 1 FROM inspector_events d
        WHERE d.sequence=a.sequence AND d.event_id=a.event_id)"""
TABLE_SOURCE = f"""(SELECT event_id, 1 AS schema_version, source_timestamp, ingest_time AS ingest_timestamp,
    'inspector'::text AS entity_type, session_id AS entity_id,
    session_id, sequence, 'inspector.' || event_kind AS event_type, payload FROM inspector_events
    UNION ALL SELECT {_COLUMNS} FROM fabric_events a WHERE {_JOURNAL_ONLY}
    UNION ALL SELECT {_COLUMNS} FROM fabric_events_archive a WHERE {_JOURNAL_ONLY}
      AND NOT EXISTS (SELECT 1 FROM fabric_events j WHERE j.entity_type='inspector'
                      AND j.sequence=a.sequence AND j.event_id=a.event_id)
    ) AS detail"""
_TABLE_PREFIX = "tables:"


def matches_basis(row, tables: bool) -> bool:
    return str(row.get("fingerprint", "")).startswith(_TABLE_PREFIX) == tables


async def require_table_coverage(conn) -> None:
    """Refuse a partial cutover while durable kinds still require equivalent replay.

    A rollup alone cannot reconstruct a session. The existing replay cursor
    also cannot disambiguate two actors sharing a sequence and event ID.
    """
    if await conn.fetchval("""
        SELECT EXISTS(SELECT 1 FROM inspector_events
                       WHERE sequence IS NULL OR source_timestamp IS NULL OR coalesce(session_id, '')='')
            OR EXISTS(SELECT 1 FROM inspector_events GROUP BY sequence,event_id HAVING count(*) > 1)
    """):
        raise ValueError("inspector detail lacks unambiguous replay keys")
    for table in ("fabric_events", "fabric_events_archive"):
        if await conn.fetchval(f"""
            SELECT EXISTS(SELECT 1 FROM {table} j
              WHERE j.entity_type='inspector' AND j.event_type <> 'inspector.preferences' AND coalesce(j.entity_id,'') <> ''
                AND (j.source IS NULL OR j.source_sequence IS NULL)
                AND NOT EXISTS (SELECT 1 FROM inspector_events d
                  WHERE d.event_id=j.event_id AND d.actor_id=coalesce(j.actor->>'id','')
                    AND d.sequence=j.sequence AND d.session_id=j.entity_id
                    AND d.ingest_time=j.ingest_timestamp AND d.source_timestamp=j.source_timestamp
                    AND d.payload=j.payload AND 'inspector.'||d.event_kind=j.event_type))
        """):
            raise ValueError("inspector detail does not cover the replay journal")


async def table_count(conn, watermark: int) -> int:
    return int(await conn.fetchval(f"SELECT count(*) FROM {TABLE_SOURCE} WHERE sequence <= $1", watermark))


# Rows the archive job moved out of fabric_events still count toward a snapshot's event_count, so a full rebuild reads both.
_WITH_ARCHIVE = f"(SELECT {_COLUMNS} FROM fabric_events UNION ALL SELECT {_COLUMNS} FROM fabric_events_archive) AS fe"
# No writer leaves a row in both tables: the archive job and fabric_compaction each move rows in one statement (DELETE ...
# RETURNING feeding the INSERT). A hand-made copy (an operator's restore) still must not be replayed twice, so the page queries
# stay a plain ordered merge of the two tables (both indexes serve them) and the reader drops the adjacent copy (see
# _first_of_each); the rebuild's own covered count anti-joins against the live table, the per-tick and boot counts do not.
_NOT_LIVE = ("NOT EXISTS (SELECT 1 FROM fabric_events f WHERE f.entity_type = 'inspector' "
             "AND f.sequence = a.sequence AND f.event_id = a.event_id)")


async def _source(conn, archived: bool) -> str:
    """The FROM expression a full rebuild reads: the live journal, plus the archive when it exists."""
    if archived and await conn.fetchval("SELECT to_regclass('fabric_events_archive') IS NOT NULL"):
        return _WITH_ARCHIVE
    return _LIVE


# Which rows count as settled (older than the settle window): by age at the time of the query, or against a cutoff taken
# once so two passes over the log see the same rows.
_SETTLED_BY_AGE = "ingest_timestamp < now() - make_interval(secs => $3)"
_SETTLED_AT = "ingest_timestamp < $3"
# What the order-key pass reads of a row: the fields ``InspectorStore._replay_order`` looks at, not the payload.
_KEY_COLUMNS = ("sequence, event_id, entity_id, source_timestamp, ingest_timestamp, "
                "CASE WHEN jsonb_typeof(payload->'_received_at') = 'number' THEN payload->>'_received_at' END AS ra, "
                "CASE WHEN jsonb_typeof(payload->'_sequence') = 'number' THEN payload->>'_sequence' END AS sq")


# Keyset condition on (sequence, event_id) with ``$1``/``$2``: the sequence is a millisecond clock, so rows tie on it and
# paging on it alone would skip the rest of a tie that straddles a page boundary. ``sequence >= $1`` keeps the partial
# sequence index usable.
_AFTER = "sequence >= $1 AND (sequence, event_id) > ($1, $2)"


def _page_sql(columns: str, source: str, settled: str) -> str:
    """One keyset page (``$1``/``$2`` = the last (sequence, event_id) seen, ``$3`` for ``settled``, ``$4`` = page size)."""
    return (f"SELECT {columns} FROM {source} WHERE {_VALID} AND {_AFTER} AND {settled} "
            "ORDER BY sequence, event_id LIMIT $4")


def _lookup_sql(source: str, settled: str) -> str:
    """The rows of a set of fabric sequences (``$1``) that ``settled`` (written with ``$3``, bound here as ``$2``) keeps, in
    (sequence, event_id) order."""
    return (f"SELECT {_COLUMNS} FROM {source} WHERE {_VALID} AND sequence = ANY($1::bigint[]) "
            f"AND {settled.replace('$3', '$2')} ORDER BY sequence, event_id")


def _first_of_each(rows):
    """``rows`` in (sequence, event_id) order without the repeats: a row the archive job copied but has not yet deleted is in
    both tables and the two copies are adjacent."""
    previous = None
    for r in rows:
        key = (r["sequence"], r["event_id"])
        if key != previous:
            yield r
        previous = key


class _OrderKeys:
    """The replay-order keys of the whole log, held as packed arrays (8 + 8 + 8 + 4 bytes a row, not a Python tuple, floats
    and an event_id string: about 200 bytes), in sorted runs of ``run_size`` rows that :meth:`merged` merges lazily.

    A key is (receive time, per-session sequence, fabric sequence, tie): ``tie`` is the row's rank among the rows that share
    its fabric sequence, in event_id order, which identifies a row without keeping its event_id. ``grouped`` puts a 4-byte
    ``group`` between the per-session sequence and the fabric sequence, to break a tie of the first two by it."""

    def __init__(self, run_size: int, *, grouped: bool = False):
        self._run_size = run_size
        self._codes = ("d", "d") + (("I",) if grouped else ()) + ("q", "I")
        self._pending: list[tuple] = []
        self._runs: list[tuple] = []

    def add(self, *key) -> None:
        self._pending.append(key)
        if len(self._pending) >= self._run_size:
            self._flush()

    def _flush(self) -> None:
        if self._pending:
            self._pending.sort()
            self._runs.append(tuple(array(code, col) for code, col in zip(self._codes, zip(*self._pending))))
            self._pending = []

    def merged(self):
        self._flush()
        return heapq.merge(*(zip(*run) for run in self._runs))

    @property
    def nbytes(self) -> int:
        return sum(a.itemsize * len(a) for run in self._runs for a in run) + 100 * len(self._pending)


UNGROUPED = 2 ** 32 - 1     # the group of a row whose entity the caller's ``groups`` does not know


async def hydrate_in_key_order(conn, store: InspectorStore, *, source: str, settled: str, arg, page: int,
                               apply=None, groups: dict | None = None, progress=None, on_page=None) -> tuple[int, int]:
    """Hydrate ``store`` from the inspector rows of ``source`` that ``settled`` keeps, in the order ``store.hydrate`` would
    sort the whole list into, holding about 28 bytes a row.

    The order is the store's own Python key (``_replay_order``: a clamped receive time with a timestamp fallback), which SQL
    cannot reproduce exactly, so the sort stays in Python. One pass reads only each row's key fields and keeps a packed key
    (:class:`_OrderKeys`), then the rows are fetched ``page`` at a time in key order by fabric sequence and hydrated off the
    event loop. ``settled`` is a SQL condition written with ``$3`` bound to ``arg`` (the same condition in both passes, so
    they see the same log). Ties on the key keep (sequence, event_id) order, or, when ``groups`` maps an entity id to a
    rank, the entity's rank first. ``apply`` takes the batches (default ``store.hydrate``), ``on_page(sequence, event_id)``
    follows the key pass, and ``progress`` (``start(phase, total)`` / ``tick(n)``) reports both. Returns (rows hydrated,
    rows seen by the key pass)."""
    apply = apply or store.hydrate
    keys = _OrderKeys(page, grouped=groups is not None)
    if progress:
        progress.start("inspector order keys")
    last, last_id, previous, tie, seen = 0, "", None, 0, 0
    while True:
        rows = await conn.fetch(_page_sql(_KEY_COLUMNS, source, settled), last, last_id, arg, page)
        for r in _first_of_each(rows):
            probe = {"sequence": int(r["sequence"]), "source_timestamp": r["source_timestamp"],
                     "ingest_timestamp": r["ingest_timestamp"],
                     "payload": {"_received_at": float(r["ra"]) if r["ra"] is not None else None,
                                 "_sequence": float(r["sq"]) if r["sq"] is not None else None}}
            recv, seq = store._replay_order(probe)
            tie = tie + 1 if probe["sequence"] == previous else 0
            previous = probe["sequence"]
            group = (groups.get(r["entity_id"], UNGROUPED),) if groups is not None else ()
            keys.add(recv, float(seq), *group, probe["sequence"], tie)
            seen += 1
        if rows:
            last, last_id = int(rows[-1]["sequence"]), rows[-1]["event_id"]
            if on_page:
                on_page(last, last_id)
            if progress:
                progress.tick(len(rows))
        if len(rows) < page:
            break
    if progress:
        progress.start("inspector hydrate", seen)
    replayed = 0
    ordered = keys.merged()
    lookup = _lookup_sql(source, settled)

    async def read(wanted):
        rows = await conn.fetch(lookup, sorted({w[0] for w in wanted}), arg)
        ties: dict = {}
        previous, tie = None, 0
        distinct = []
        for r in _first_of_each(rows):
            tie = tie + 1 if r["sequence"] == previous else 0
            previous = r["sequence"]
            ties[(r["sequence"], r["event_id"])] = tie
            distinct.append(dict(r))
        streams, _ = _rebuild_events(distinct)
        by_key = {(e["sequence"], ties[(e["sequence"], e["event_id"])]): e
                  for stream in streams.values() for e in stream}
        return [by_key[w] for w in wanted if w in by_key]

    # The next batch is read while this one is applied off the loop: the database wait and the hydrate no longer queue.
    # Only one statement is ever in flight on ``conn``; ``apply`` runs the batches strictly in key order.
    wanted = [(k[-2], k[-1]) for k in itertools.islice(ordered, page)]
    reading = asyncio.ensure_future(read(wanted)) if wanted else None
    try:
        while wanted:
            batch = await reading
            reading, applied = None, wanted
            wanted = [(k[-2], k[-1]) for k in itertools.islice(ordered, page)]
            reading = asyncio.ensure_future(read(wanted)) if wanted else None
            await asyncio.to_thread(apply, batch)
            replayed += len(batch)
            if progress:
                progress.tick(len(applied))
    finally:
        if reading is not None:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
    return replayed, seen


def parse_inspector_snapshots(raw) -> dict:
    """Validate ``control_plane.inspector_snapshots`` (YAML only) and return ``{"enabled", "interval_seconds"}``.

    Absent or empty means off with the default interval. Anything malformed raises ``ValueError`` rather than being
    guessed at, so a typo cannot silently leave the optimisation in an unintended state."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("inspector_snapshots must be a mapping")
    unknown = sorted(set(raw) - _KEYS, key=str)
    if unknown:
        raise ValueError(f"inspector_snapshots: unknown key(s) {unknown}; allowed: {sorted(_KEYS)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("inspector_snapshots.enabled must be a boolean")
    interval = raw.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval < MIN_INTERVAL_SECONDS:
        raise ValueError(f"inspector_snapshots.interval_seconds must be a number >= {MIN_INTERVAL_SECONDS}")
    return {"enabled": enabled, "interval_seconds": float(interval)}


# How far below the watermark a row that has not settled yet can sit. The sequence is the millisecond clock at ingest, so
# the two differ by milliseconds; an hour is far beyond any clock step and still a small slice of the log.
_UNSETTLED_SPAN_MS = 3_600_000


def live_count_sql(table: str = _LIVE, *, settled_before: str | None = None) -> str:
    """Inspector rows of ``table`` with an entity id at or below the watermark ``$1``, only those ingested before
    ``settled_before`` (a SQL expression) when given.

    Filtering on ``entity_id`` and ``ingest_timestamp`` directly reads every row of the log, which outgrew the worker's
    statement timeout. So everything is counted from the sequence index alone and the rare rows to leave out are
    subtracted: blank ids come from the stream index, unsettled rows from the newest slice. An unsettled row older than
    that slice is counted. The snapshot has passed it and will never consume it, so the mismatch that forces a rebuild
    only comes before the row settles instead of after."""
    rows = f"SELECT count(*) FROM {table} WHERE entity_type = 'inspector' AND sequence <= $1"
    sql = f"SELECT ({rows}) - ({rows} AND entity_id IS NULL) - ({rows} AND entity_id = '')"
    if settled_before is not None:
        sql += (f" - ({rows} AND sequence > $1 - {_UNSETTLED_SPAN_MS} AND entity_id IS NOT NULL AND entity_id <> ''"
                f" AND ingest_timestamp >= {settled_before})")
    return sql


async def live_inspector_count(conn, watermark: int, table: str = _LIVE) -> int:
    """Live inspector rows at or below ``watermark``, settled or not: what a boot compares with the snapshot's count."""
    return int(await conn.fetchval(live_count_sql(table), int(watermark)))


async def archived_inspector_count(conn, watermark: int, *, distinct: bool = False) -> int:
    """Inspector rows moved out of ``fabric_events`` into the archive at or below ``watermark``. The snapshot consumed them,
    so they count toward its ``event_count``; 0 when the archive table does not exist. ``distinct`` leaves out the rows that
    are also still in ``fabric_events`` (a copy no job makes; a rebuild, which replays such a row once, counts that way)."""
    if not await conn.fetchval("SELECT to_regclass('fabric_events_archive') IS NOT NULL"):
        return 0
    anti = f"AND {_NOT_LIVE}" if distinct else ""
    return int(await conn.fetchval(f"SELECT count(*) FROM fabric_events_archive a WHERE {_VALID} AND a.sequence <= $1 {anti}",
                                   int(watermark)))


def _cursor_of(state: dict) -> tuple[int, str] | None:
    """The (sequence, event_id) a stored snapshot says it consumed up to; None for one written without it."""
    cursor = state.get("cursor")
    if isinstance(cursor, list) and len(cursor) == 2 and type(cursor[0]) is int and isinstance(cursor[1], str):
        return cursor[0], cursor[1]
    return None


def encode(state: dict) -> bytes:
    return gzip.compress(json.dumps(state, separators=(",", ":")).encode(), compresslevel=3)


def decode(body: bytes) -> dict:
    return json.loads(gzip.decompress(bytes(body)))


def refuse_clock_dependent(store: InspectorStore) -> None:
    """Retention and whole-session eviction are relative to the clock: a replay run now would not give this store."""
    if (why := store.clock_sensitive()) is not None:
        raise SnapshotStale(f"its result would depend on when it was written ({why})")


def apply_to_store(store: InspectorStore, row: dict | None, events: list[dict], backfill=None) -> str:
    """Rebuild ``store`` from a snapshot ``row`` plus the ``events`` that came after it, or from ``events`` alone.

    ``events`` are the inspector events the boot loaded: all of them, or, when the source verified the snapshot and
    skipped the rows below its watermark (``row["skipped_upto"]``), only the newer ones. ``backfill()`` then returns
    the skipped rows for the case where the snapshot is refused here. Returns "snapshot" or "full:<reason>"; the
    store is complete either way, and untouched by a refused snapshot."""
    if row is None:
        store.hydrate(events)
        return "full:no snapshot"
    try:
        watermark = int(row["watermark"])
        covered = row.get("covered_count")
        if covered is None:
            covered = sum(1 for e in events if isinstance(e.get("sequence"), int) and e["sequence"] <= watermark)
        if int(covered) + int(row.get("archived_count") or 0) != int(row["event_count"]):
            raise SnapshotStale("the event log below the watermark is not the one the snapshot consumed")
        state = decode(row["body"])
        if state.get("watermark") != watermark or state.get("count") != int(row["event_count"]):
            raise SnapshotStale("snapshot row and body disagree")
        store.load_state(state)
        refuse_clock_dependent(store)                       # before the delta: nothing is hydrated for a snapshot we will drop
        delta = [e for e in events if not (isinstance(e.get("sequence"), int) and e["sequence"] <= watermark)]
        store.hydrate_delta(delta)
        refuse_clock_dependent(store)                       # the delta may add a preference or an eviction of its own
        return "snapshot"
    except SnapshotStale as exc:
        reason = str(exc)
    except (OSError, EOFError, ValueError, TypeError, KeyError) as exc:     # corrupt gzip/json, odd row
        reason = f"unreadable snapshot ({type(exc).__name__})"
    # load_state is all-or-nothing and hydrate_delta checks before it mutates, but a refusal after load_state
    # leaves the loaded snapshot in place: start over from an empty projection.
    store.reset_replay()
    if row.get("skipped_upto") is not None:
        if backfill is None:
            raise RuntimeError("inspector rows were skipped for a snapshot that was then refused, and there is no way "
                               "to load them; refusing to start with an incomplete inspector")
        skipped = backfill()
        if matches_basis(row, True):
            # Envelopes for the source ledger loaded even below the watermark.
            present = {(e["sequence"], e["event_id"]) for e in events}
            skipped = [e for e in skipped if (e["sequence"], e["event_id"]) not in present]
        events = [*skipped, *events]
    store.hydrate(events)
    return f"full:{reason}"


class SnapshotWriter:
    """Run :meth:`tick` from the worker loop; it does nothing until ``interval`` seconds have passed."""

    def __init__(self, make_store, *, interval: float = 600.0, settle: float = 60.0, clock=time.monotonic, tables: bool = False):
        self.tables = tables
        self._make_store = make_store
        self.interval = interval
        self.settle = settle
        self._clock = clock
        self._last: float | None = None
        self._shadow: InspectorStore | None = None
        # (sequence, event_id) of the last row the shadow consumed: the sequence is a millisecond clock, so a row can tie with
        # the watermark on sequence and come later on event_id, and an incremental fetch must resume from the pair.
        self._cursor: tuple[int, str] | None = None
        self.last_outcome = "not run"

    async def tick(self, conn) -> str:
        now = self._clock()
        if self._last is not None and now - self._last < self.interval:
            return "waiting"
        self._last = now
        try:
            self.last_outcome = await self._advance(conn)
            log.info("inspector snapshot %s", self.last_outcome)
        except Exception as exc:        # never take the worker down; the boot falls back to a full replay
            log.exception("inspector snapshot failed: %s", str(exc) or type(exc).__name__)   # a TimeoutError has no text
            self._shadow, self._cursor = None, None
            self.last_outcome = f"failed: {type(exc).__name__}"
        return self.last_outcome

    async def _advance(self, conn) -> str:
        if self._shadow is None:
            if self.tables:
                await require_table_coverage(conn)
            self._shadow = await self._seed(conn)
            if self._shadow.replay_count == 0 and self._shadow.replay_watermark < 0:
                return await self._rebuild(conn)       # nothing seeded: a live-only fetch would mismatch, then rebuild anyway
        shadow = self._shadow
        events = await self._fetch(conn, shadow.replay_watermark, self._cursor)
        try:
            await asyncio.to_thread(shadow.hydrate_delta, events)
        except SnapshotStale as exc:
            log.warning("inspector snapshot restarts from the full log: %s", exc)
            return await self._rebuild(conn)
        covered = await self._covered(conn, shadow.replay_watermark)
        if int(covered) != shadow.replay_count:
            log.warning("inspector snapshot missed or lost events (%s stored, %s consumed); rebuilding", covered, shadow.replay_count)
            return await self._rebuild(conn)
        return await self._write(conn, shadow, len(events))

    async def _seed(self, conn) -> InspectorStore:
        shadow = self._make_store()
        row = await conn.fetchrow("SELECT watermark, event_count, body, fingerprint FROM inspector_snapshots WHERE id = 1")
        if row is not None and matches_basis(row, self.tables):
            try:
                state = decode(row["body"])
                cursor = _cursor_of(state)
                if cursor is None:
                    # Written before the cursor existed. The in-order replay of that code keyed rows by sequence alone, so a
                    # snapshot it wrote can have fed one of two same-millisecond rows twice and dropped the other with the
                    # count still right; the only way to tell is to replay once and write one that carries the cursor.
                    raise SnapshotStale("stored snapshot has no cursor; rebuilding once")
                shadow.load_state(state)
                self._cursor = cursor
                return shadow
            except (SnapshotStale, OSError, EOFError, ValueError, TypeError, KeyError) as exc:
                log.warning("stored inspector snapshot ignored: %s", exc)
        self._cursor = None
        return self._make_store()

    async def _rebuild(self, conn) -> str:
        """Rebuild the shadow from the whole log, one page at a time so memory stays bounded by ``_PAGE``.

        ``hydrate`` replays in (receive time, per-session sequence) order, not fabric-sequence order. Pages are in
        fabric-sequence order, so feeding them one by one (``hydrate_delta``) is exactly a full replay only while each
        page's order keys do not precede what earlier pages consumed. The first page that does (``SnapshotStale``)
        abandons the streaming pass for :meth:`_replay_in_order`."""
        self._shadow = shadow = self._make_store()
        self._cursor = None
        fetched, cutoff = 0, None
        try:
            async for page in self._pages(conn, -1, archived=True):
                await asyncio.to_thread(shadow.hydrate_delta, page)
                fetched += len(page)
        except SnapshotStale as exc:
            log.warning("inspector snapshot rebuild is out of replay order across pages (%s); replaying the log in one pass", exc)
            self._shadow = shadow = self._make_store()
            self._cursor = None
            fetched, cutoff = await self._replay_in_order(conn, shadow)
        covered = await self._covered(conn, shadow.replay_watermark, cutoff, distinct=True)
        if int(covered) != shadow.replay_count:
            self._shadow, self._cursor = None, None
            return "rebuild did not match the stored log; nothing written"
        return await self._write(conn, shadow, fetched)

    async def _covered(self, conn, watermark: int, cutoff=None, *, distinct: bool = False) -> int:
        """Settled inspector rows at or below ``watermark``, archived ones included. ``cutoff`` is the fixed time a replay read
        with; without it, rows settle by age at the time of the query."""
        if self.tables:
            bound = "now() - make_interval(secs => $2)" if cutoff is None else "$2"
            return int(await conn.fetchval(
                f"SELECT count(*) FROM {TABLE_SOURCE} WHERE sequence <= $1 AND ingest_timestamp < {bound}",
                watermark, self.settle if cutoff is None else cutoff))
        if cutoff is None:
            live = await conn.fetchval(live_count_sql(settled_before="now() - make_interval(secs => $2)"),
                                       watermark, self.settle)
        else:
            live = await conn.fetchval(live_count_sql(settled_before="$2"), watermark, cutoff)
        return int(live) + await archived_inspector_count(conn, watermark, distinct=distinct)

    async def _replay_in_order(self, conn, shadow: InspectorStore) -> tuple[int, object]:
        """Replay the whole log in exact replay order with bounded memory per row held.

        The order is the store's own Python key (``_replay_order``: a clamped receive time with a timestamp fallback), which
        SQL cannot reproduce exactly, so the sort stays in Python. One pass reads only each row's key fields and keeps a
        packed key (:class:`_OrderKeys`, about 28 bytes a row: a 10M-row log is roughly 280 MB, where a tuple with the event_id
        was 2-3 GB), then the rows are fetched ``_PAGE`` at a time in key order by fabric sequence and hydrated. Both passes
        read the rows settled before one cutoff, so they see the same log. Ties on the key keep (sequence, event_id) order.
        Returns the rows replayed and that cutoff, which the caller counts the log with."""
        source = TABLE_SOURCE if self.tables else await _source(conn, True)
        cutoff = await conn.fetchval("SELECT now() - make_interval(secs => $1)", self.settle)

        def follow(sequence: int, event_id: str) -> None:
            self._cursor = (sequence, event_id)

        replayed, _ = await hydrate_in_key_order(conn, shadow, source=source, settled=_SETTLED_AT, arg=cutoff,
                                                 page=_PAGE, on_page=follow)
        return replayed, cutoff

    async def _row_pages(self, conn, after: int, archived: bool = False, cursor: tuple[int, str] | None = None):
        """Raw inspector rows newer than ``after`` (or than the ``cursor`` pair, which also takes the rest of a sequence tie),
        ``_PAGE`` rows at a time, in (fabric-sequence, event_id) order. ``archived`` also reads the archive table (a full
        rebuild; an incremental fetch is above every archived row). ``self._cursor`` follows the last row yielded."""
        last, last_id = cursor or (after + 1, "")         # (after + 1, "") sorts before every real row above ``after``
        source = TABLE_SOURCE if self.tables else await _source(conn, archived)
        while True:
            page = await conn.fetch(_page_sql(_COLUMNS, source, _SETTLED_BY_AGE), last, last_id, self.settle, _PAGE)
            if not page:
                return
            last, last_id = int(page[-1]["sequence"]), page[-1]["event_id"]
            self._cursor = (last, last_id)
            yield [dict(r) for r in _first_of_each(page)]
            if len(page) < _PAGE:
                return

    async def _pages(self, conn, after: int, archived: bool = False, cursor: tuple[int, str] | None = None):
        """Like :meth:`_row_pages`, each page folded into the shape a boot sees (via ``_rebuild_events``)."""
        async for rows in self._row_pages(conn, after, archived, cursor):
            streams, _ = _rebuild_events(rows)
            yield [e for stream in streams.values() for e in stream]

    async def _fetch(self, conn, after: int, cursor: tuple[int, str] | None = None) -> list[dict]:
        """Inspector events newer than ``after`` / ``cursor`` (all pages), in the same shape a boot sees (via ``_rebuild_events``)."""
        rows: list[dict] = []
        async for page in self._row_pages(conn, after, cursor=cursor):
            rows.extend(page)
        streams, _ = _rebuild_events(rows)
        return [e for stream in streams.values() for e in stream]

    async def _write(self, conn, shadow: InspectorStore, fetched: int) -> str:
        if fetched == 0 and await conn.fetchval("SELECT 1 FROM inspector_snapshots WHERE id = 1") == 1:
            return "unchanged"
        state = await asyncio.to_thread(shadow.export_state)
        if self._cursor is not None:
            state["cursor"] = list(self._cursor)       # an extra key: a snapshot without it (older code) still loads
        body = await asyncio.to_thread(encode, state)
        await conn.execute(
            "INSERT INTO inspector_snapshots (id, schema_version, fingerprint, watermark, event_count, body, created_at) "
            "VALUES (1, $1, $2, $3, $4, $5, now()) ON CONFLICT (id) DO UPDATE SET schema_version = EXCLUDED.schema_version, "
            "fingerprint = EXCLUDED.fingerprint, watermark = EXCLUDED.watermark, event_count = EXCLUDED.event_count, "
            "body = EXCLUDED.body, created_at = EXCLUDED.created_at",
            state["version"], (_TABLE_PREFIX if self.tables else "") + state["fingerprint"],
            state["watermark"], state["count"], body)
        return f"written ({state['count']} events, {len(body) // 1024} KiB)"
