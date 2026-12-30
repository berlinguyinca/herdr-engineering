"""Durable <-> structured bridge (Spec §106, §114-115).

The API/UI serve from the in-memory ``ControlPlaneRepo``. ``load_into``
hydrates a (typically fresh) repo from a read-only durable view of the Phase-1
Postgres tables (``missions``, ``sessions``, ``services``, ``hosts``,
``fabric_events``), mapping each row into the repo's canonical record shape.

The mapping is a pure function of a ``DurableSource`` (a small read-only
protocol), so it is fully unit-testable with fakes — no live Postgres needed in
CI. ``PostgresSource`` is the real asyncpg-backed implementation.
"""
from __future__ import annotations

import asyncio
import copy
import datetime as _dt
import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from .envelope import ENVELOPE_ONLY_TYPES
from .events import V2_COLUMNS
from .service_catalog import normalize_project, normalize_source_port, track_availability


def _recovery_events_sql(table: str, skip_inspector_upto: int | None = None) -> str:
    """Read all streams, eliding only interior, equivalent snapshot heartbeats.

    Latest-per-type alone is unsafe: historical rows can contain partial fields,
    counter increments, transitions, or replay identities. Instead, retain both
    ends of each consecutive equivalent snapshot run. Observation clock fields
    are ignored ONLY in the comparison; the original first/last rows preserve
    their exact clocks, explicit clears and identity/observation-state changes.
    Every non-snapshot row is a barrier, including ALL v2 envelopes (ledger hashes, gaps, actor domains).
    Original rows/IDs/sequences are returned; this never rewrites durable history.
    Window only identities/signatures, then fetch retained rows by their physical
    locations within this same MVCC statement. The TID scan avoids sorting wide
    event/envelope rows or transferring discarded payloads to Python. This query
    targets the ordinary (non-partitioned) fabric_events table in our migrations.

    Fold complete entity partitions through indexed lateral reads, so a large
    journal does not require one global window sort. The original stream index
    supports the lookup; migration 0014 supplies arrival order within each stream.
    OFFSET 0 keeps signature calculation below the window rather than
    evaluating JSON normalization separately for lag/lead/current expressions.
    Other streams bypass the window entirely. This is not a hard startup bound:
    changing observations and append-only/private histories still cost O(history).
    Startup is read-only: it must never create an index on production.

    ``skip_inspector_upto``: a verified inspector snapshot already holds the effect of those rows (envelope rows still
    load: the ledger replays them and the snapshot never covered them).
    """
    skip = ""
    if skip_inspector_upto is not None:
        skip = (f"AND NOT (entity_type = 'inspector' AND sequence <= {int(skip_inspector_upto)} "
                "AND (source IS NULL OR source_sequence IS NULL))")
    return f"""
        WITH streams AS (
            SELECT DISTINCT entity_type, entity_id FROM {table}
            WHERE entity_type IN ('service', 'session', 'host') AND entity_id IS NOT NULL
        ), neighbors AS (
            SELECT partition_rows.* FROM streams
            CROSS JOIN LATERAL (
                SELECT snapshots.*, lag(recovery_snapshot) OVER arrival AS recovery_previous,
                       lead(recovery_snapshot) OVER arrival AS recovery_next,
                       max(sequence) OVER arrival AS recovery_max
                FROM (
                    SELECT ctid AS recovery_tid, entity_type, entity_id, ingest_timestamp, sequence, event_id,
                           CASE WHEN schema_version = 1
                        AND num_nonnulls({', '.join(V2_COLUMNS)}) = 0
                        AND (
                            (entity_type = 'service' AND event_type = 'ServiceUpdated'
                             AND payload ?& ARRAY['service_name', 'host_id', 'port', 'status',
                                 'route', 'description', 'owner', 'session_id', 'ownership',
                                 'unavailable_since', 'metadata_updated_at'])
                            OR (entity_type = 'service' AND event_type = 'ServiceMetadataObserved'
                                AND payload ?& ARRAY['host_id', 'source_port', 'ownership', 'session_id',
                                    'verified_origin', 'repository_id', 'commit_sha', 'listener_identity',
                                    'metadata_observation', 'metadata_updated_at', 'service_created_at', 'service_updated_at'])
                            OR (entity_type = 'service' AND event_type = 'ServiceListenerObserved'
                                AND payload ?& ARRAY['service_id', 'host_id', 'source_port', 'port', 'status',
                                    'discovery_source', 'endpoint_scope', 'created_at', 'updated_at',
                                    'ownership', 'session_id', 'verified_origin', 'listener_identity',
                                    'metadata_observation', 'metadata_updated_at'])
                            OR (entity_type = 'session' AND event_type = 'SessionUpdated'
                                AND payload ?& ARRAY['host_id', 'mission_id', 'agent_role', 'model', 'status'])
                            OR (entity_type = 'host' AND event_type = 'HostHeartbeat'
                                AND payload ?& ARRAY['host_name', 'tailnet_ip', 'cpu', 'mem'])
                        ) THEN jsonb_build_array(event_type, mission_id, session_id,
                            CASE WHEN entity_type = 'service' THEN
                                payload - ARRAY['metadata_updated_at', 'updated_at']
                                  #- '{{metadata_observation,observed_at}}'
                                  #- '{{ownership,observed_at}}'
                                  #- '{{verified_origin,verified_at}}'
                                  #- '{{verified_origin,ownership,observed_at}}'
                                 ELSE payload END)
                        END AS recovery_snapshot
                    FROM {table} e
                    WHERE e.entity_type = streams.entity_type AND e.entity_id = streams.entity_id
                    ORDER BY ingest_timestamp, sequence, event_id
                    OFFSET 0
                ) snapshots
                WINDOW arrival AS (ORDER BY ingest_timestamp, sequence, event_id
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
            ) partition_rows
        )
        SELECT * FROM {table} WHERE ctid = ANY(ARRAY(
          SELECT ctid FROM {table}
          WHERE entity_type NOT IN ('service', 'session', 'host')
             OR entity_type IS NULL OR entity_id IS NULL
          UNION ALL
          SELECT recovery_tid FROM neighbors
          WHERE recovery_snapshot IS NULL
           OR recovery_snapshot IS DISTINCT FROM recovery_previous
           OR recovery_snapshot IS DISTINCT FROM recovery_next
           OR sequence = recovery_max
        )) {skip}
        ORDER BY ingest_timestamp, sequence, event_id
    """


def _iso(value: Any):
    if isinstance(value, _dt.datetime):
        return value.isoformat()
    return value


class DurableSource:
    """Read-only durable view of control-plane state (sync protocol)."""

    def missions(self) -> list[dict]:
        raise NotImplementedError

    def sessions(self) -> list[dict]:
        raise NotImplementedError

    def services(self) -> list[dict]:
        raise NotImplementedError

    def hosts(self) -> list[dict]:
        raise NotImplementedError

    def events(self) -> list[dict]:
        raise NotImplementedError


def env_seconds(name: str, default: float | None, *, allow_zero: bool = False) -> float | None:
    """Seconds from the environment; the default when unset, unreadable or not positive (zero only if ``allow_zero``)."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 or (allow_zero and value == 0) else default




class _LoopRunner:
    """Runs coroutines on a single dedicated event loop (daemon thread).

    asyncpg connections are bound to the loop they were created on and cannot
    be used across separate ``asyncio.run`` calls, so all async work (connect
    AND fetch) must happen on one persistent loop.
    """

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="herdr-cp-pg-loop", daemon=True)
        self._thread.start()

    def run(self, coro: Any, timeout: float | None = None):
        """Run ``coro`` on the loop and wait at most ``timeout`` seconds (forever when None, unless the opt-in
        HERDR_CP_BRIDGE_WAIT_TIMEOUT_S is set; projection recovery reads must not be cut short).

        On timeout the coroutine is cancelled and ``TimeoutError`` is raised, so a hung database never holds the caller."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout if timeout is not None
                                 else env_seconds("HERDR_CP_BRIDGE_WAIT_TIMEOUT_S", None))
        except TimeoutError:
            future.cancel()
            raise


class PostgresSource(DurableSource):
    """Asyncpg-backed durable source (runs its queries via ``run``).

    Construct with ``dsn`` for a real Postgres (lazily connects on its own
    persistent loop so connect+fetch share one loop), or with a ``conn`` plus
    ``run`` for tests.
    """

    def __init__(self, conn: Any = None, *, run: Callable | None = None,
                 events_table: str = "fabric_events", dsn: str | None = None,
                 use_checkpoints: bool = True, checkpoint_publish: bool = False,
                 inspector_snapshots: bool = False, inspector_tables: bool = False,
                 checkpoint_lock_wait: float = 0.0,
                 checkpoint_budgets: Any = None, require_checkpoint: bool = False):
        self._owned_runner = None
        if run is None:
            self._owned_runner = _LoopRunner()
            run = self._owned_runner.run
        self._conn = conn
        self._dsn = dsn
        self._run = run
        self._events_table = events_table
        self._inspector_snapshots = inspector_snapshots
        self._inspector_tables = inspector_tables
        self._cache: dict | None = None
        self.recovery_metrics: dict = {}
        self._query_lock = threading.RLock()
        self.checkpoint_enabled = bool(use_checkpoints and dsn and events_table == 'fabric_events')
        self.checkpoint_publish = checkpoint_publish
        self.require_checkpoint = require_checkpoint
        self.checkpoint_lock_wait = checkpoint_lock_wait
        self.checkpoint_budgets = checkpoint_budgets  # None = projection_recovery defaults
        self.recovery_info = None
        self._history_provider = None
        self._history_closed = False

    def recover_projection(self, repo):
        from .projection_recovery import CheckpointRebuildRequired, recover_repository

        if not self.checkpoint_enabled:
            if self.require_checkpoint:
                raise CheckpointRebuildRequired()
            return None
        try:
            return recover_repository(repo, self)
        except Exception as exc:
            if self.checkpoint_publish or self.require_checkpoint:
                raise
            import logging
            logging.getLogger(__name__).warning('checkpoint recovery unavailable (%s); replaying complete retained history',type(exc).__name__)
            from .projection_recovery import _reset_private
            _reset_private(repo)
            self.recovery_info={'mode':'full_replay','reason':type(exc).__name__}
            if self._conn is not None and self._conn.is_closed():
                self._conn=None
            self._cache=None
            return None

    def close(self):
        with self._query_lock:
            if self._history_closed:
                return
            self._history_closed = True
            if self._history_provider is not None:
                self._history_provider.close()
            if self._conn is not None and not self._conn.is_closed():
                self._run(self._conn.close())
            if self._owned_runner is not None:
                self._owned_runner._loop.call_soon_threadsafe(self._owned_runner._loop.stop)
                self._owned_runner._thread.join(timeout=3)

    def _load(self) -> dict:
        with self._query_lock:
            if self._cache is None:
                self._cache = self._run(self._fetch_all())
            return self._cache

    async def _fetch_all(self) -> dict:
        if self._conn is None:
            if self._dsn is None:
                raise ValueError("PostgresSource needs a conn or dsn")
            import asyncpg
            self._conn = await asyncpg.connect(self._dsn)
        conn = self._conn
        use_cursor = callable(getattr(conn, "cursor", None)) and callable(getattr(conn, "transaction", None))
        if callable(getattr(conn, "transaction", None)):
            # Entity rows and the complete event log must share one snapshot.
            # asyncpg cursors require a transaction; keep all work on our loop.
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                return await self._fetch_snapshot(use_cursor=use_cursor)
        # Lightweight fetch-only connections remain supported by the bridge tests.
        return await self._fetch_snapshot(use_cursor=False)

    async def _fetch_snapshot(self, *, use_cursor: bool) -> dict:
        from .repo import _BootPhases
        phase = _BootPhases("event load")
        conn = self._conn
        recovery_started = time.monotonic()
        snapshot = {
            "missions": [dict(r) for r in await conn.fetch("SELECT * FROM missions")],
            "sessions": [dict(r) for r in await conn.fetch("SELECT * FROM sessions")],
            "services": [dict(r) for r in await conn.fetch("SELECT * FROM services")],
            "hosts": [dict(r) for r in await conn.fetch("SELECT * FROM hosts")],
        }
        phase("entity tables")
        from .recovery_checkpoint import load_checkpoint_events
        if self._inspector_tables:
            from .inspector_snapshot import require_table_coverage
            await require_table_coverage(conn)
        checkpoint = (await load_checkpoint_events(conn)
                      if self._events_table == "fabric_events" and not self._inspector_tables else None)
        if checkpoint is not None:
            # The checkpoint carries every inspector row, so nothing is skipped; the snapshot still saves the replay of
            # the rows below its watermark (the repo counts them in the loaded events and refuses a mismatch).
            snapshot["events"], self.recovery_metrics = checkpoint
            row, _ = await self._inspector_snapshot_row(conn)
            snapshot["inspector_snapshot"] = (
                {k: v for k, v in row.items() if k not in ("covered_count", "skipped_upto")} if row else None)
            return snapshot
        inspector_row, skip_upto = await self._inspector_snapshot_row(conn)
        query = _recovery_events_sql(self._events_table, skip_upto)
        if use_cursor:
            events = []
            decode = 0.0
            async for row in conn.cursor(query, prefetch=1000):
                started = time.perf_counter()
                event = dict(row)
                # Decode while each bounded batch is alive so the complete raw
                # JSON text never coexists with the complete decoded replay.
                event["payload"] = _ev_payload(event)
                for name in ("actor", "evidence_refs"):
                    if name in event:
                        event[name] = _v2_value(name, event[name])
                events.append(event)
                decode += time.perf_counter() - started
            phase(f"event rows streamed ({len(events)} rows; {decode:.1f}s of it decoding in Python, the rest waiting on Postgres)")
        else:
            events = [dict(row) for row in await conn.fetch(query)]
        if self._inspector_tables:
            from .inspector_snapshot import TABLE_SOURCE
            # Keep source envelopes for the ledger. Supply missing detail from
            # the same source as the snapshot, including on a cold boot.
            above = -1 if skip_upto is None else skip_upto
            missing = f"""SELECT * FROM {TABLE_SOURCE} WHERE sequence > $1 AND NOT EXISTS (
                SELECT 1 FROM fabric_events j WHERE j.entity_type='inspector'
                  AND j.sequence=detail.sequence AND j.event_id=detail.event_id)
                ORDER BY ingest_timestamp, sequence, event_id"""
            if use_cursor:
                async for detail in conn.cursor(missing, above, prefetch=1000):
                    events.append(dict(detail))
            else:
                events.extend(dict(r) for r in await conn.fetch(missing, above))
        snapshot["events"] = events
        self.recovery_metrics = {
            "mode": "full", "loaded_events": len(events),
            "elapsed_seconds": round(time.monotonic() - recovery_started, 3),
        }
        snapshot["inspector_snapshot"] = inspector_row
        return snapshot

    @staticmethod
    def _savepoint(conn):
        """A nested transaction (savepoint) when the connection has one, so a failed lookup rolls back to it instead of
        aborting the boot's repeatable-read transaction; a no-op context for the lightweight fetch-only connections."""
        import contextlib
        return conn.transaction() if callable(getattr(conn, "transaction", None)) else contextlib.nullcontext()

    async def _inspector_snapshot_row(self, conn) -> tuple[dict | None, int | None]:
        """The stored inspector snapshot and, when the event log below its watermark is verifiably the one it
        consumed, that watermark (the boot then does not load those rows). An optimisation only: a missing table
        or row, or any doubt, means every row loads and the repo replays them all."""
        if not self._inspector_snapshots:
            return None, None
        try:
            async with self._savepoint(conn):
                row = await conn.fetchrow("SELECT schema_version, fingerprint, watermark, event_count, body "
                                          "FROM inspector_snapshots WHERE id = 1")
                if row is None:
                    return None, None
                from .inspector_snapshot import matches_basis, table_count
                row = dict(row)
                if not matches_basis(row, self._inspector_tables):
                    return None, None
                if self._inspector_tables:
                    watermark = int(row["watermark"])
                    row["covered_count"] = await table_count(conn, watermark)
                    if row["covered_count"] != int(row["event_count"]):
                        return None, None
                    row["skipped_upto"] = watermark
                    return row, watermark
                covered = await conn.fetchval(
                    f"SELECT count(*) FROM {self._events_table} WHERE entity_type = 'inspector' AND entity_id IS NOT NULL "
                    "AND entity_id <> '' AND sequence <= $1", int(row["watermark"]))
                row["covered_count"] = int(covered)
                archived = 0
                if self._events_table == "fabric_events":
                    from .inspector_snapshot import archived_inspector_count
                    archived = await archived_inspector_count(conn, int(row["watermark"]))
                row["archived_count"] = archived      # rows the archive job moved out; the snapshot consumed them
                if int(covered) + archived != int(row["event_count"]):
                    return row, None
                row["skipped_upto"] = int(row["watermark"])
                return row, int(row["watermark"])
        except Exception:  # noqa: BLE001
            return None, None

    def inspector_backfill(self) -> list[dict]:
        """The inspector rows a boot skipped because a snapshot covered them, for the case where the repo refuses
        that snapshot. Same shape as the rows the boot normally loads."""
        row = self._load().get("inspector_snapshot") or {}
        upto = row.get("skipped_upto")
        if upto is None:
            return []
        return self._run(self._fetch_backfill(int(upto)))

    async def _fetch_backfill(self, upto: int) -> list[dict]:
        if self._conn is None:
            import asyncpg
            self._conn = await asyncpg.connect(self._dsn)
        if self._inspector_tables:
            from .inspector_snapshot import TABLE_SOURCE
            rows = await self._conn.fetch(f"SELECT * FROM {TABLE_SOURCE} WHERE sequence <= $1 "
                                          "ORDER BY ingest_timestamp, sequence, event_id", upto)
            streams, _ = _rebuild_events([dict(r) for r in rows], reuse=True)
            return [e for stream in streams.values() for e in stream]
        rows = await self._conn.fetch(
            f"SELECT * FROM {self._events_table} WHERE entity_type = 'inspector' AND sequence <= $1 "
            "AND (source IS NULL OR source_sequence IS NULL) ORDER BY ingest_timestamp, sequence", upto)
        out = []
        for r in rows:
            event = dict(r)
            event["payload"] = _ev_payload(event)
            for name in ("actor", "evidence_refs"):
                if name in event:
                    event[name] = _v2_value(name, event[name])
            out.append(event)
        streams, _ = _rebuild_events(out, reuse=True)
        return [e for stream in streams.values() for e in stream]

    def missions(self) -> list[dict]:
        return self._load()["missions"]

    def sessions(self) -> list[dict]:
        return self._load()["sessions"]

    def services(self) -> list[dict]:
        return self._load()["services"]

    def hosts(self) -> list[dict]:
        return self._load()["hosts"]

    def events(self) -> list[dict]:
        with self._query_lock:
            if "events" not in self._load():
                # Replay consumes the heavy cache. Later explicit reads get a
                # fresh recovery snapshot, never an empty placeholder.
                self._cache = self._run(self._fetch_all())
            return self._cache["events"]

    def inspector_snapshot(self) -> dict | None:
        return self._load().get("inspector_snapshot")

    def take_events(self) -> list[dict]:
        """Transfer event-row ownership to replay; retain cheap resource reads."""
        with self._query_lock:
            self.events()
            return self._cache.pop("events")

    async def _history_connection(self):
        if self._conn is None or (self._dsn and self._conn.is_closed()):
            if not self._dsn:
                raise ValueError("PostgresSource needs a conn or dsn")
            import asyncpg
            self._conn = await asyncpg.connect(self._dsn, timeout=5)
        return self._conn

    def history_page(self, entity_type, entity_id, *, limit=50, before=None):
        return self._read_history(lambda reader: reader.page(entity_type, entity_id, limit=limit, before=before),
                                  cursor=True)

    def inspector_page(self, session_id, *, limit, before=None, cutoff=None, kinds=None, mode="journal"):
        """One bounded page of durable inspector rows older than the ring (see inspector_history)."""
        from .inspector_history import fetch_page
        table = '"' + str(self._events_table).replace('"', '""') + '"'

        async def read():
            await self._history_connection()
            return await fetch_page(self._conn, table, session_id, limit=limit, before=before,
                                    cutoff=cutoff, kinds=kinds, mode=mode, archive_table=table[:-1] + '_archive"')
        with self._query_lock:
            if self._history_closed:
                from .projection_history import DurableHistoryUnavailable
                raise DurableHistoryUnavailable("closed")
            return self._run(read())

    def recent_events(self, limit=50):
        return self._read_history(lambda reader: reader.recent_events(limit))

    def weekly_session_history(self):
        return self._read_history(lambda reader: reader.weekly_session_history())

    def _read_history(self, read, *, cursor=False):
        from .durable_history import DurableHistoryReader
        from .projection_history import DurableHistoryUnavailable

        async def query():
            try:
                conn = await self._history_connection()
            except Exception as exc:
                raise DurableHistoryUnavailable(type(exc).__name__) from None
            return await read(DurableHistoryReader(conn, events_table=self._events_table))

        with self._query_lock:
            if self._history_closed:
                raise DurableHistoryUnavailable("closed")
            try:
                return self._run(query())
            except ValueError as exc:
                if cursor:
                    raise
                raise DurableHistoryUnavailable(type(exc).__name__) from None
            except Exception as exc:
                raise DurableHistoryUnavailable(type(exc).__name__) from None

    def history_stream(self, entity_type, entity_id):
        return self._read_history(lambda reader: reader.stream(entity_type, entity_id))


def _v2_value(name: str, value: Any) -> Any:
    """Envelope v2 column from a fabric_events row (jsonb arrives as str)."""
    if name in ("actor", "evidence_refs") and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _rebuild_events(rows: list[dict], *, reuse: bool = False) -> tuple[dict, list]:
    """Fold rows into streams/order; reuse only source-owned, transferred rows."""
    streams: dict = {}
    order: list = []
    for row in rows:
        etype, eid = row.get("entity_type"), row.get("entity_id")
        if not etype or not eid:
            continue
        key = f"{etype}|{eid}"
        stream = streams.setdefault(key, [])
        seq = int(row.get("sequence", len(stream)))
        event = {
            "event_id": row.get("event_id"),
            "schema_version": row.get("schema_version") or 1,
            "source_timestamp": _iso(row.get("source_timestamp")),
            "ingest_timestamp": _iso(row.get("ingest_timestamp")),
            "entity_type": etype, "entity_id": eid,
            "mission_id": row.get("mission_id"),
            "session_id": row.get("session_id"),
            "sequence": seq, "event_type": row.get("event_type"),
            "payload": _ev_payload(row),     # asyncpg yields jsonb as str; every consumer expects a dict
            **{name: _v2_value(name, row.get(name))
               for name in V2_COLUMNS if row.get(name) is not None},
        }
        if reuse:
            row.clear()
            row.update(event)
            event = row
        stream.append(event)
        if not (row.get("source_sequence") is not None and etype in ENVELOPE_ONLY_TYPES):
            order.append((etype, eid, seq))
    for stream in streams.values():
        stream.sort(key=lambda e: e["sequence"])
    return streams, order


def _ev_payload(event: dict) -> dict:
    """Return an event's payload as a dict (asyncpg yields jsonb as a str)."""
    p = event.get("payload") or {}
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except (ValueError, TypeError):
            p = {}
    return p


def _reconstruct_from_events(streams: dict, *, initial_core=None,
                             initial_operator_policies=None) -> tuple[dict, dict, dict, dict, dict]:
    """Replay the event log to rebuild hosts/missions/sessions/services/artifacts.

    ``streams`` is the ``{stream: [events]}`` dict from ``_rebuild_events``.
    Flattened into ingest order, this reconstructs the structured entities that
    the durable write path persists *as events*, so ingestion survives a
    restart even though only ``fabric_events`` is written to. Returns
    ``(missions, sessions, hosts, services, artifacts)`` dicts keyed by id.
    """
    import copy
    seed = initial_core or {}
    missions: dict = copy.deepcopy(seed.get('missions', {}))
    sessions: dict = copy.deepcopy(seed.get('sessions', {}))
    hosts: dict = copy.deepcopy(seed.get('hosts', {}))
    services: dict = copy.deepcopy(seed.get('services', {}))
    artifacts: dict = copy.deepcopy(seed.get('artifacts', {}))
    operator_policies: dict = copy.deepcopy(initial_operator_policies or {})
    flat: list[dict] = []
    for stream in streams.values():
        flat.extend(stream)
    flat.sort(key=lambda e: (e.get("ingest_timestamp") or "",
                             e.get("sequence") or 0, e.get('event_id') or '',
                             str((e.get('actor') or {}).get('id') or '')))
    for ev in flat:
        et, eid = ev.get("entity_type"), ev.get("entity_id")
        if not et or not eid:
            continue
        if ev.get("source_sequence") is not None and et in ENVELOPE_ONLY_TYPES:
            continue  # envelope-only row; the handler's own events rebuild state
        ts = _iso(ev.get("source_timestamp"))
        p = _ev_payload(ev)
        etype = ev.get("event_type") or ""
        if et == "host":
            if etype == "HostPolicyChanged":
                if "_envelope" in p:
                    continue
                previous = operator_policies.get(eid) or {}
                if p.get('revision', -1) >= previous.get('revision', -1):
                    operator_policies[eid] = p
                # Policy edits are not evidence that the host is alive.
                host = hosts.get(eid)
                if host is not None:
                    host["scheduler_policy"] = p
                continue
            h = hosts.setdefault(eid, {
                "host_id": eid, "host_name": None, "tailnet_ip": None,
                "cpu": None, "mem": None, "status": "healthy",
                "created_at": ts, "updated_at": ts,
            })
            if p.get("host_name"):
                h["host_name"] = p["host_name"]
            if p.get("tailnet_ip"):
                h["tailnet_ip"] = p["tailnet_ip"]
            if p.get("cpu") is not None:
                h["cpu"] = p["cpu"]
            if p.get("mem") is not None:
                h["mem"] = p["mem"]
            if isinstance(p.get("inventory"), dict):
                h["inventory"] = {**p["inventory"], "collected_at": ts}
            for key in ("host_uid", "aliases", "platform", "scheduler_owned", "scheduler_trusted",
                        "scheduler_policy", "scheduler_capacity"):
                if key in p:
                    h[key] = p[key]
            h["status"] = "unavailable" if "unavailable" in etype.lower() else p.get("status", "healthy")
            h["last_seen"] = ts
            h["updated_at"] = ts
        elif et == "mission":
            source = p.get("source") or (eid.split(":", 1)[0] if ":" in eid else "herdr")
            mission_id = eid.removeprefix(source + ":") if source != "herdr" else eid
            m = missions.setdefault(eid, {
                "mission_id": mission_id, "mission_key": eid, "source": source,
                "title": eid, "purpose": "",
                "stage": "active", "status": "active", "created_at": ts,
                "updated_at": ts, "sessions": [], "cwd": None,
            })
            if p.get("title"):
                m["title"] = p["title"]
            if p.get("purpose"):
                m["purpose"] = p["purpose"]
            if p.get("cwd"):
                m["cwd"] = p["cwd"]
            for field in ("repository_id", "commit_sha"):
                if field in p:
                    m[field] = p[field]
            if etype == "MissionStageChanged" and p.get("to"):
                m["stage"] = m["status"] = p["to"]
            elif p.get("stage"):
                m["stage"] = m["status"] = p["stage"]
            m["updated_at"] = ts
        elif et == "session":
            s = sessions.setdefault(eid, {
                "session_id": eid, "mission_id": None, "host_id": None,
                "agent_role": "", "model": "", "status": "active",
                "created_at": ts, "updated_at": ts, "messages": 0,
                "tool_calls": 0, "cwd": None, "branch": None, "pid": None,
                "cmdline": None, "summary": None, "attach": None,
            })
            if p.get("mission_id"):
                s["mission_id"] = p["mission_id"]
            if p.get("host_id"):
                s["host_id"] = p["host_id"]
            if p.get("agent_role"):
                s["agent_role"] = p["agent_role"]
            if p.get("model"):
                s["model"] = p["model"]
            for k in ("cwd", "branch", "pid", "cmdline", "summary", "attach"):
                if p.get(k):
                    s[k] = p[k]
            if p.get("workspace_id") and p["workspace_id"] != s.get("workspace_id"):
                s["workspace_name"] = None
            for k in ("workspace_id", "workspace_name", "pane_id", "terminal_id", "herdr_session", "machine", "agent_session",
                      "revision", "interactive_ready", "launch_pending", "state_change_seq",
                      "repository_id", "commit_sha", "worktree_id", "mission_key", "mission_source",
                      "transcript", "parent_session_id", "name", "runtime"):
                if p.get(k) is not None or (k == "commit_sha" and k in p):
                    s[k] = p[k]
            # Command receipts are transport state, never observed agent state.
            if etype in {"SessionStarted", "SessionUpdated"} and p.get("status"):
                s["status"] = p["status"]
            if etype == "SessionCommandSettled" and p.get("status") == "delivered":
                s["messages"] = (s.get("messages") or 0) + 1
            if "messagesent" in etype.lower() or etype == "SessionMessage":
                s["messages"] = (s.get("messages") or 0) + 1
            if "toolcalled" in etype.lower() or etype == "SessionToolCall":
                s["tool_calls"] = (s.get("tool_calls") or 0) + 1
            s["updated_at"] = ts
        elif et == "artifact":
            a = artifacts.setdefault(eid, {
                "artifact_id": eid, "session_id": None, "mission_id": None,
                "original_filename": None, "mime_type": None,
                "size_bytes": 0, "sha256": None, "storage_key": None,
                "status": "available", "materializations": 0,
                "artifact_type": "other",
                "created_at": ts, "updated_at": ts,
            })
            for k in ("session_id", "mission_id", "mime_type", "size_bytes",
                      "sha256", "storage_key", "artifact_type", "created_by"):
                if p.get(k):
                    a[k] = p[k]
            if p.get("filename"):
                a["original_filename"] = p["filename"]
            a["updated_at"] = ts
        elif et == "service":
            if etype == "ServiceRetired":
                # An operator action, not a report: it must not refresh updated_at.
                svc = services.setdefault(eid, {"service_id": eid, "created_at": ts, "updated_at": ts})
                svc["retired_at"] = p.get("retired_at") or ts
                continue
            if etype == "ServiceMetadataObserved":
                svc = services.setdefault(eid, {"service_id": eid,
                    "created_at": p.get("service_created_at"), "updated_at": p.get("service_updated_at")})
                for key in ("host_id", "source_port", "ownership", "session_id", "verified_origin",
                            "repository_id", "commit_sha", "listener_identity", "metadata_observation", "metadata_updated_at"):
                    if key in p:
                        svc[key] = p[key]
                continue
            defaults = {
                "service_id": eid, "service_name": eid, "host_id": None,
                "port": 0, "session_id": None, "route": None,
                "description": None, "owner": None,
                "status": "healthy",
                "created_at": ts, "updated_at": ts,
            }
            svc = services.setdefault(eid, defaults)
            # A metadata/retirement event may precede the first health report.
            # Fill its missing shape without overwriting observed metadata.
            for key, value in defaults.items():
                svc.setdefault(key, value)
            if p.get("host_id"):
                svc["host_id"] = p["host_id"]
            if p.get("service_name"):
                svc["service_name"] = p["service_name"]
            if p.get("port") is not None:
                svc["port"] = p["port"]
            if "session_id" in p:
                svc["session_id"] = p["session_id"]
            elif ev.get("session_id"):
                svc["session_id"] = ev["session_id"]
            if "ownership" in p:
                svc["ownership"] = p["ownership"]
            if "verified_origin" in p:
                svc["verified_origin"] = p["verified_origin"]
            for field in ("repository_id", "commit_sha", "listener_identity", "metadata_observation", "metadata_updated_at",
                          "discovery_source", "endpoint_scope"):
                if field in p:
                    svc[field] = p[field]
            if p.get("route"):
                svc["route"] = p["route"]
            if p.get("description"):
                svc["description"] = p["description"]
            if p.get("owner"):
                svc["owner"] = p["owner"]
            status = "unavailable" if "unavailable" in etype.lower() else p.get("status", svc["status"])
            track_availability(svc, status, ts)
            if "unavailable_since" in p:
                svc["unavailable_since"] = p["unavailable_since"]
            if "project" in p:
                svc["project"] = normalize_project(p["project"])
            if "source_port" in p:
                svc["source_port"] = normalize_source_port(p["source_port"])
            if p.get("status"):
                svc["status"] = p["status"]
            svc["status"] = "unavailable" if "unavailable" in etype.lower() \
                else svc["status"]
            svc["url"] = None if svc.get("endpoint_scope") == "local_only" else (svc["route"] or f"http://{svc['host_id']}:{svc['port']}")
            svc["updated_at"] = ts
    for hid, policy in operator_policies.items():
        host = hosts.setdefault(hid, {'host_id': hid, 'host_name': hid})
        if policy.get('revision', -1) >= (host.get('scheduler_policy') or {}).get('revision', -1):
            host['scheduler_policy'] = policy
    for sid, s in sessions.items():
        mid = s.get("mission_key", s.get("mission_id"))
        if mid and mid in missions and sid not in missions[mid]["sessions"]:
            missions[mid]["sessions"].append(sid)
    return missions, sessions, hosts, services, artifacts


def load_into(repo, source: DurableSource) -> dict:
    recover = getattr(source, 'recover_projection', None)
    if callable(recover):
        result = recover(repo)
        if result is not None:
            return result
    return _load_full_into(repo, source)


def _load_full_into(repo, source: DurableSource, *, core_override=None,
                    projection_state=None, capture_event_core=False) -> dict:
    """Hydrate ``repo`` from ``source``. Idempotent; returns counts.

    Designed for a fresh repo at server startup: replaces all structured state
    with the durable view so the API/UI read exactly what Postgres holds.

    **Ownership contract**: when ``core_override`` is provided, this function takes
    ownership of the dict values (they are not copied). The caller must not mutate
    ``core_override`` after calling this function.
    """
    from .repo import _BootPhases
    phase = _BootPhases("load_into")
    if isinstance(source, PostgresSource):
        # Refresh a previously consumed snapshot BEFORE reading its tables.
        source.events()
        phase("Postgres fetch and decode (see 'event load' lines above for the split)")
    missions: dict = {}
    for row in source.missions():
        mid = row["mission_id"]
        created = _iso(row.get("created_at"))
        missions[mid] = {
            "mission_id": mid,
            "title": row.get("title", ""),
            "purpose": row.get("purpose") or "",
            "stage": row.get("stage") or row.get("status") or "ready",
            "status": row.get("status") or row.get("stage") or "ready",
            "cwd": row.get("cwd"),
            "created_at": created,
            "updated_at": _iso(row.get("updated_at") or row.get("created_at")),
            "sessions": [],
        }

    sessions: dict = {}
    for row in source.sessions():
        sid = row["session_id"]
        mid = row.get("mission_id")
        sessions[sid] = {
            "session_id": sid, "mission_id": mid,
            "agent_role": row.get("agent_role") or "",
            "model": row.get("model") or "",
            "status": row.get("status") or "active",
            "cwd": row.get("cwd"), "branch": row.get("branch"),
            "pid": row.get("pid"), "cmdline": row.get("cmdline"),
            "summary": row.get("summary"), "attach": row.get("attach"),
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at") or row.get("created_at")),
            "messages": row.get("messages") or 0,
            "tool_calls": row.get("tool_calls") or 0,
        }
        if mid in missions:
            missions[mid]["sessions"].append(sid)

    services: dict = {}
    for row in source.services():
        svcid = row["service_id"]
        services[svcid] = {
            "service_id": svcid, "service_name": row.get("service_name"),
            "host_id": row.get("host_id"), "port": row.get("port"),
            "session_id": row.get("session_id"), "ownership": row.get("ownership"),
            "repository_id": row.get("repository_id"), "commit_sha": row.get("commit_sha"),
            "verified_origin": row.get("verified_origin"), "metadata_updated_at": row.get("metadata_updated_at"),
            "metadata_observation": row.get("metadata_observation"), "listener_identity": row.get("listener_identity"),
            "source_port": row.get("source_port"), "discovery_source": row.get("discovery_source"),
            "endpoint_scope": row.get("endpoint_scope"),
            "status": row.get("status") or "healthy",
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at") or row.get("created_at")),
            "url": None if row.get("endpoint_scope") == "local_only" else f"http://{row.get('host_id')}:{row.get('port')}",
        }

    hosts: dict = {}
    for row in source.hosts():
        hid = row["host_id"]
        hosts[hid] = {
            "host_id": hid, "host_name": row.get("hostname"),
            "tailnet_ip": row.get("tailnet_ip") or row.get("tailnet_ipv4"),
            "status": row.get("status") or "healthy",
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at") or row.get("created_at")),
        }

    if callable(getattr(source, 'take_events', None)):
        events, event_order = _rebuild_events(source.take_events(), reuse=True)
    else:
        events, event_order = _rebuild_events(source.events())
    phase("group rows into streams")

    # Reconstruct the ingestion-managed entities from the event log so durable
    # events (the only thing the write-through sink persists) survive restart.
    # Structured-table rows still win where they carry richer state; event
    # replay fills in entities whose events were persisted but whose structured
    # row was never written.
    def _overlay(base: dict, extra: dict) -> None:
        """Fill gaps in ``base`` from ``extra``; structured rows win."""
        for k, v in extra.items():
            if k == "sessions":
                merged = base.setdefault("sessions", [])
                for sid in v:
                    if sid not in merged:
                        merged.append(sid)
            elif base.get(k) in (None, "", []):
                base[k] = v

    if core_override is None:
        rmissions, rsessions, rhosts, rservices, rartifacts = _reconstruct_from_events(events)
    else:
        rmissions, rsessions, rhosts, rservices, rartifacts = (
            core_override[name]  # Ownership transfer: core_override is isolated
            for name in ('missions', 'sessions', 'hosts', 'services', 'artifacts'))
    if capture_event_core:
        # Capture BEFORE the overlay loop mutates rmissions/rsessions/etc.
        # Keep deepcopy here because the overlay loop will mutate these objects.
        repo._checkpoint_event_core = copy.deepcopy(dict(zip(
            ('missions','sessions','hosts','services','artifacts'),
            (rmissions,rsessions,rhosts,rservices,rartifacts))))
    phase("reconstruct entities from events")
    for mid, m in rmissions.items():
        _overlay(missions.setdefault(mid, m), m)
    for sid, s in rsessions.items():
        _overlay(sessions.setdefault(sid, s), s)
    for hid, h in rhosts.items():
        _overlay(hosts.setdefault(hid, h), h)
    for svcid, s in rservices.items():
        base = services.setdefault(svcid, s)
        # The event sink writes fabric_events, not the structured service table.
        # A stale table row must not hide a later outage or a healthy return.
        try:
            event_at = _dt.datetime.fromisoformat(s["updated_at"])
            row_at = _dt.datetime.fromisoformat(base["updated_at"])
            event_is_newer = bool(event_at.tzinfo and row_at.tzinfo and event_at >= row_at)
        except (ValueError, TypeError, KeyError):
            event_is_newer = False
        had_since = "unavailable_since" in base
        row_since = base.get("unavailable_since")
        try:
            metadata_is_newer = bool(s.get("metadata_updated_at") and (
                not base.get("metadata_updated_at") or
                _dt.datetime.fromisoformat(s["metadata_updated_at"]) >= _dt.datetime.fromisoformat(base["metadata_updated_at"])))
        except (TypeError, ValueError):
            metadata_is_newer = False
        _overlay(base, s)
        if metadata_is_newer:
            for key in ("ownership", "session_id", "verified_origin", "repository_id", "commit_sha",
                        "listener_identity", "metadata_observation", "metadata_updated_at"):
                if key in s:
                    base[key] = s[key]
        if not event_is_newer:
            if had_since:
                base["unavailable_since"] = row_since
            else:
                base.pop("unavailable_since", None)
        if event_is_newer:
            for key in ("status", "updated_at", "unavailable_since"):
                if key in s:
                    base[key] = s[key]
            for key in ("port", "route", "owner", "description", "session_id", "project", "source_port"):
                if s.get(key) not in (None, "", 0):
                    base[key] = s[key]
            if s.get("route") or (s.get("host_id") and s.get("port")):
                base["url"] = s["url"]
    # Artifacts have no structured table; the event log is their only durable
    # source. Payload bytes are not in the event (they live in the object
    # store) so only metadata is rebuilt here.
    artifacts: dict = {}
    for aid, a in rartifacts.items():
        artifacts[aid] = a
    # Rebuild membership after overlaying event-proven session bindings. A
    # stale structured row must not leave an association in another namespace.
    for mission in missions.values():
        mission["sessions"] = []
    for sid, s in sessions.items():
        mid = s.get("mission_key", s.get("mission_id"))
        if mid in missions and sid not in missions[mid]["sessions"]:
            missions[mid]["sessions"].append(sid)

    restored_state = {
        **(projection_state or {}),
        "version": 1,
        "missions": missions, "sessions": sessions, "services": services,
        "hosts": hosts, "artifacts": artifacts, "blobs": {}, "leases": {},
        "telemetry": (projection_state or {}).get('telemetry', {}),
        "events": events, "event_order": event_order,
        "inspector_snapshot": (source.inspector_snapshot()
                               if callable(getattr(source, "inspector_snapshot", None)) else None),
        "inspector_backfill": getattr(source, "inspector_backfill", None),
    }
    for key in ('leases', 'scheduler_reservations', 'scheduler_leases'):
        if key in (projection_state or {}):
            restored_state[key] = projection_state[key]
    if getattr(source, 'source_ledger', None) is not None:
        restored_state['source_ledger'] = source.source_ledger
    if capture_event_core:
        from .projection_checkpoint import (
            CORE_TYPES,
            PRIVATE_REPLAY_TYPES,
            event_time,
            operator_policies,
        )
        repo._checkpoint_core_cursors = {key: max(event_time(row) for row in stream)
            for key, stream in events.items() if key.split('|', 1)[0] in CORE_TYPES and stream}
        repo._checkpoint_operator_policies = operator_policies(
            [row for key, stream in events.items() if key.startswith('host|') for row in stream])
        # Retain references to event rows. Publication copies their nested payloads.
        repo._checkpoint_inspector_preferences = [row
            for stream in events.values() for row in stream
            if row.get('entity_type') == 'inspector' and row.get('event_type') == 'inspector.preferences'
            and (row.get('payload') or {}).get('scope') == 'global']
        repo._checkpoint_private_streams = {
            key: rows
            for key, rows in events.items()
            if key.split('|', 1)[0] in PRIVATE_REPLAY_TYPES}
    repo.import_state(restored_state)
    # Compact projection recovery must not truncate the raw history API.
    repo._durable_history = source if isinstance(source, PostgresSource) else None
    return {"missions": len(missions), "sessions": len(sessions),
            "services": len(services), "hosts": len(hosts),
            "events": len(event_order), "artifacts": len(artifacts)}
