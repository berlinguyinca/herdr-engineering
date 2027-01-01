"""Durable write-through sink (Spec §50): persist recorded repo events.

The in-memory ``ControlPlaneRepo`` is the live view served by the API/UI.
``record_event`` is the single choke point every entity mutation flows through
(it already broadcasts to SSE listeners). This sink makes the same events
durable by appending them to the Postgres event log (``fabric_events``) via the
async ``EventStore``, bridged to the synchronous web request path through a
dedicated event loop (``_LoopRunner``), so a restart re-hydrates exactly what
was ingested.
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

from . import launch_stop
from .agent_identity import (
    AGENT_IDENTITY_LOCK,
    AgentIdentityConflict,
    AgentIdentityRegistry,
    AgentIdentityVersionConflict,
)
from .bridge import _LoopRunner, _rebuild_events, env_seconds
from .events import V2_COLUMNS, Event, EventStore

log = logging.getLogger(__name__)

#: Bounds on the sink's one database connection (seconds); override with the named environment variable.
SINK_CONNECT_TIMEOUT_S = 5.0     # HERDR_CP_SINK_CONNECT_TIMEOUT_S: opening the connection
SINK_COMMAND_TIMEOUT_S = 10.0    # HERDR_CP_SINK_COMMAND_TIMEOUT_S: one statement
SINK_WAIT_TIMEOUT_S = 15.0       # HERDR_CP_SINK_WAIT_TIMEOUT_S: the caller's wait; above the two, so they fire first
#: After a failed write, best-effort writes are skipped (counted as dropped) for this long, so a hung database costs
#: the repo's event lock one timeout, not one per event. HERDR_CP_SINK_RETRY_COOLDOWN_S (0 disables).
SINK_RETRY_COOLDOWN_S = 5.0
SINK_TERMINATE_TIMEOUT_S = 2.0   # waiting for the loop to terminate a discarded connection
SINK_LOG_INTERVAL_S = 30.0       # at most one failure log line per interval


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    from datetime import UTC
    return datetime.now(UTC)


def prune_events_sql(table: str) -> str:
    """The retention DELETE; migration 0003 indexes fabric_events(entity_type, source_timestamp) for it."""
    return f"DELETE FROM {table} WHERE entity_type=$1 AND source_timestamp < $2"


def prune_scheduler_observations_sql(table: str) -> str:
    """Delete every row of the entity type ($1) that is not among its entity's newest $2 by sequence."""
    return (f"DELETE FROM {table} t USING (SELECT entity_id, sequence FROM ("
            f"SELECT entity_id, sequence, row_number() OVER (PARTITION BY entity_id ORDER BY sequence DESC) AS rank "
            f"FROM {table} WHERE entity_type=$1) ranked WHERE rank > $2) old "
            f"WHERE t.entity_type=$1 AND t.entity_id=old.entity_id AND t.sequence=old.sequence")


def _dict_to_event(ev: dict) -> Event:
    return Event(
        event_id=ev.get("event_id") or f"ev_{secrets.token_hex(16)}",
        schema_version=ev.get("schema_version", 1),
        source_timestamp=_parse_dt(ev.get("source_timestamp")),
        ingest_timestamp=_parse_dt(ev.get("ingest_timestamp")),
        entity_type=ev.get("entity_type", ""),
        entity_id=ev.get("entity_id", ""),
        session_id=ev.get("session_id"),
        sequence=ev.get("sequence", 0),
        event_type=ev.get("event_type", ""),
        payload=ev.get("payload") or {},
        **{name: ev.get(name) for name in V2_COLUMNS},
        trace_id=ev.get("trace_id"),
    )


class EventAlreadyStored(RuntimeError):
    """The durable log already holds this event_id (not a write failure)."""


class DurableEventSink:
    """Persists each recorded repo event to the durable event log.

    Construct with a ``dsn`` (lazily connects on its own loop) or with an
    existing asyncpg ``conn`` plus ``run`` (tests).
    """

    verify_agent_identity_noop = True

    def __init__(self, dsn: str | None = None, *, conn: Any = None,
                 run: Callable | None = None,
                 events_table: str = "fabric_events"):
        if run is None:
            runner = _LoopRunner()
            wait = env_seconds("HERDR_CP_SINK_WAIT_TIMEOUT_S", SINK_WAIT_TIMEOUT_S)
            run = lambda coro: runner.run(coro, timeout=wait)  # noqa: E731
            self._terminate_run = lambda coro: runner.run(coro, timeout=SINK_TERMINATE_TIMEOUT_S)  # noqa: E731
        else:
            self._terminate_run = run
        self._dsn = dsn
        self._conn = conn
        self._run = run
        self._events_table = events_table
        from .hourly_usage import HourlyUsage
        self.hourly_usage = HourlyUsage(dsn, run) if dsn and events_table == "fabric_events" else None
        self._store = EventStore(conn, table=events_table)
        self._write_lock = threading.RLock()
        self._maintenance_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._failed = 0
        self._dropped = 0
        self._last_failure_mono: float | None = None
        self._last_failure_wall: str | None = None
        self._last_failure_reason: str | None = None
        self._last_success_wall: str | None = None
        self._failing_since_success = False
        self._retry_after = 0.0
        self._next_log = 0.0
        self._suppressed = 0

    # ---------------------------------------------------------- failure visibility
    def write_health(self) -> dict:
        """Counters for health: failed durable writes, events dropped from the best-effort path, the last failure.

        The reason is the exception class and a category only (never a message), so no DSN or credential can reach it."""
        with self._stats_lock:
            # degraded until a write succeeds: elapsed time alone proves nothing about the database
            return {"degraded": self._failing_since_success, "failed_writes": self._failed, "dropped_events": self._dropped,
                    "last_failure_at": self._last_failure_wall, "last_failure_reason": self._last_failure_reason,
                    "last_success_at": self._last_success_wall}

    def _note_success(self) -> None:
        with self._stats_lock:
            self._failing_since_success = False
            self._last_success_wall = datetime.now().astimezone().isoformat(timespec="seconds")

    def _note_failure(self, exc: BaseException, what: str) -> None:
        if isinstance(exc, TimeoutError):
            category = "timeout"
        elif isinstance(exc, OSError) or type(exc).__module__.startswith("asyncpg"):
            category = "database"
        else:
            category = "error"
        reason = f"{category}: {type(exc).__name__}"
        now = time.monotonic()
        with self._stats_lock:
            self._failed += 1
            self._failing_since_success = True
            self._last_failure_mono = now
            self._last_failure_wall = datetime.now().astimezone().isoformat(timespec="seconds")
            self._last_failure_reason = reason
            self._retry_after = now + env_seconds("HERDR_CP_SINK_RETRY_COOLDOWN_S", SINK_RETRY_COOLDOWN_S, allow_zero=True)
            emit = now >= self._next_log
            suppressed = self._suppressed
            if emit:
                self._next_log, self._suppressed = now + SINK_LOG_INTERVAL_S, 0
            else:
                self._suppressed += 1
        if emit:
            log.warning("durable sink failed to persist %s (%s); %d earlier failures not logged",
                        what, reason, suppressed)

    def _discard_connection(self) -> None:
        """Drop a connection whose state is unknown (a timed-out or failed command); the next write reconnects."""
        conn = self._store._conn
        if not self._dsn or conn is None:
            return                      # an injected connection cannot be reopened

        async def terminate():
            conn.terminate()            # on the loop: asyncio transports are not thread-safe
        try:
            self._terminate_run(terminate())
        except Exception:               # noqa: BLE001 - already unusable
            pass
        self._conn = None
        self._store = EventStore(None, table=self._events_table)

    def _call(self, coro):
        """Run on the loop; a timeout or lost connection discards the connection before the error propagates."""
        try:
            return self._run(coro)
        except (TimeoutError, OSError, ConnectionError):
            self._discard_connection()
            raise
        except Exception as exc:        # noqa: BLE001
            if type(exc).__module__.startswith("asyncpg") and "onnection" in type(exc).__name__:
                self._discard_connection()
            raise

    def _ensure_store(self) -> None:
        conn = self._store._conn
        closed = getattr(conn, "is_closed", None)
        if self._dsn and (conn is None or (callable(closed) and closed())):
            import asyncpg
            self._conn = self._call(asyncpg.connect(
                self._dsn, timeout=env_seconds("HERDR_CP_SINK_CONNECT_TIMEOUT_S", SINK_CONNECT_TIMEOUT_S),
                command_timeout=env_seconds("HERDR_CP_SINK_COMMAND_TIMEOUT_S", SINK_COMMAND_TIMEOUT_S)))
            self._store = EventStore(self._conn, table=self._events_table)

    def record(self, ev: dict) -> None:
        """Persist one event. Best-effort: never raises, never breaks the repo.

        While the database is failing, writes are skipped for a short cooldown (counted as dropped) so the caller,
        which holds the repo's event lock, is not made to wait out a timeout per event."""
        self._best_effort(self.record_required, ev)

    def _best_effort(self, write, *args):
        with self._stats_lock:
            skip = time.monotonic() < self._retry_after
            if skip:
                self._dropped += 1
        if skip:
            return
        try:
            write(*args)
        except Exception:               # noqa: BLE001 - already counted and logged by record_required
            with self._stats_lock:
                self._dropped += 1

    def record_inspector(self, ev: dict, mode) -> None:
        """Required writes bypass the cooldown, as they do in journal mode."""
        from .inspector import REQUIRED_DURABLE_KINDS

        if ev["payload"]["kind"] in REQUIRED_DURABLE_KINDS:
            self._record_inspector_required(ev, mode)
        else:
            self._best_effort(self._record_inspector_required, ev, mode)

    def _record_inspector_required(self, ev: dict, mode) -> None:
        try:
            with self._write_lock:
                self._ensure_store()
                self._call(self._write_inspector(ev, mode))
        except EventAlreadyStored:
            raise
        except Exception as exc:
            self._note_failure(exc, "inspector write")
            raise
        self._note_success()

    async def _write_inspector(self, ev: dict, mode) -> None:
        from .inspector_kinds import is_moved
        from .inspector_store_sql import InspectorWriteMode, insert_inspector_event

        async with self._store._conn.transaction():
            if not await insert_inspector_event(self._store._conn, ev):
                raise EventAlreadyStored("duplicate inspector detail")
            if mode != InspectorWriteMode.TABLES or not is_moved(ev["payload"]["kind"]):
                if not await self._store.append(_dict_to_event(ev)):
                    raise EventAlreadyStored("duplicate inspector journal event")

    def record_required(self, ev: dict) -> dict | None:
        """Persist a command receipt, propagating failure before side effects."""
        try:
            result = self._write_event(ev)
        except (EventAlreadyStored, AgentIdentityConflict, ValueError):
            raise                       # a duplicate or a rejected request, not a failed write (conflicts are ValueErrors)
        except Exception as exc:
            self._note_failure(exc, f"event {ev.get('event_id')}")
            raise
        self._note_success()
        return result

    def _write_event(self, ev: dict) -> dict | None:
        # The synchronous web server has concurrent request threads; asyncpg
        # permits one operation per connection, including reconnection.
        with self._write_lock:
            self._ensure_store()
            if ev.get("entity_type") == "agent_identity":
                return self._call(self._record_agent_identity(ev))
            event = _dict_to_event(ev)
            if (event.entity_type in {"scheduler_reservation", "scheduler_lease", "scheduler_observation"}
                    or event.event_type == "HostPolicyChanged"):
                event = replace(event, sequence=self._call(self._store.next_sequence(
                    event.entity_type, event.entity_id)))
            # append() returns False only for an existing event_id; any write
            # error propagates from here unchanged.
            if not self._call(self._store.append(event)):
                raise EventAlreadyStored(
                    "durable event insert was not acknowledged "
                    "(event_id already stored)")

    async def _record_agent_identity(self, ev: dict) -> dict:
        """Validate global reservations and publish on the same database cut.

        Independent processes can have older in-memory registries. Return the
        acknowledged durable event rather than publishing a tentative local name.
        """
        if ev.get("event_type") != "agent_identity.updated":
            raise ValueError("invalid private agent identity event type")
        AgentIdentityRegistry().hydrate([ev])
        conn = self._store._conn
        # A waiter must read AFTER the previous lock holder commits, even if
        # the connection's default isolation is repeatable read.
        async with conn.transaction(isolation="read_committed"):
            await conn.execute("SET LOCAL lock_timeout='5s'")
            await conn.execute("SELECT pg_advisory_xact_lock($1)", AGENT_IDENTITY_LOCK)
            rows = await conn.fetch("""
                SELECT * FROM fabric_events
                WHERE entity_type = 'agent_identity'
                ORDER BY ingest_timestamp, sequence, event_id
            """)
            from .projection_replay import decode_row
            streams, _ = _rebuild_events([decode_row(row) for row in rows])
            history = [event for stream in streams.values() for event in stream]
            registry = AgentIdentityRegistry()
            registry.hydrate(history, quarantine_conflicts=True, tolerate_version_resets=True)
            identity, proposed = ev["entity_id"], ev["payload"]

            def current_event():
                for event in reversed(history):
                    if event["entity_type"] != "agent_identity" or event["entity_id"] != identity:
                        continue
                    candidate = AgentIdentityRegistry()
                    candidate.hydrate([event])
                    if candidate.get(identity) == registry.get(identity):
                        return copy.deepcopy(event)
                raise ValueError("canonical agent identity has no durable acknowledgement")

            if proposed["version"] == 1 and registry.get(identity) is not None:
                if registry.is_conflicted(identity):
                    raise AgentIdentityConflict("saved agent name is ambiguous; use its stable identity")
                return current_event()
            if proposed["version"] == 1:
                registry.allocate(identity, proposed["display_name"])
            else:
                try:
                    registry.rename(identity, proposed["display_name"], proposed["version"] - 1)
                except AgentIdentityVersionConflict as error:
                    error.current_event = current_event()
                    error.current_conflicted = registry.is_conflicted(identity)
                    raise
                if registry.get(identity)["version"] < proposed["version"]:
                    return current_event()  # A globally verified no-op never appends another event.
            stored = _dict_to_event({**ev, "payload": copy.deepcopy(registry._records[identity])})
            if not await self._store.append(stored):
                raise EventAlreadyStored("durable log already holds this identity event")
            normalized, _ = _rebuild_events([asdict(stored)])
            return next(iter(normalized.values()))[0]
    @contextmanager
    def _transaction(self):
        """One transaction on the sink's connection, shared with writes made by this thread inside it."""
        with self._write_lock:
            self._ensure_store()
            conn = self._store._conn
            self._call(conn.execute("BEGIN"))
            try:
                yield conn
                self._call(conn.execute("COMMIT"))
            except BaseException as exc:
                if self._store._conn is conn and not isinstance(exc, TimeoutError):
                    # best effort: a failing rollback must not mask the original error
                    with contextlib.suppress(Exception):
                        self._call(conn.execute("ROLLBACK"))
                raise

    @contextmanager
    def scheduler_admission(self):
        """Serialize admission across control-plane processes in PostgreSQL."""
        with self._transaction() as conn:
            self._call(conn.execute("SELECT pg_advisory_xact_lock(724965310221)"))
            rows = self._call(conn.fetch(
                f"SELECT DISTINCT ON (entity_id) payload FROM {self._events_table} "
                "WHERE entity_type='scheduler_reservation' "
                "ORDER BY entity_id, sequence DESC"))
            yield [json.loads(row["payload"]) if isinstance(row["payload"], str)
                   else dict(row["payload"]) for row in rows]

    def require_launch_allowed(self) -> None:
        """Emergency STOP check for a claim; only inside ``scheduler_admission`` or ``launch_claim``."""
        try:
            self._call(launch_stop.require_launch_allowed(self._store._conn))
        except launch_stop.LaunchStopped:
            raise
        except Exception as exc:
            self._note_failure(exc, "Emergency STOP check")
            raise launch_stop.StopStateUnreadable from exc

    @contextmanager
    def launch_claim(self):
        """A transaction that refuses during Emergency STOP and holds STOP off until it commits."""
        with self._transaction():
            self.require_launch_allowed()
            yield

    def scheduler_leases(self):
        """Read latest lease state while the caller holds the admission lock."""
        rows = self._call(self._store._conn.fetch(
            f"SELECT DISTINCT ON (entity_id) entity_id, payload FROM {self._events_table} "
            "WHERE entity_type='scheduler_lease' ORDER BY entity_id, sequence DESC"))
        return {row["entity_id"]: json.loads(row["payload"]) if isinstance(row["payload"], str)
                else dict(row["payload"]) for row in rows}

    def scheduler_observations(self):
        """Latest token-bound host facts, read under the admission transaction."""
        rows = self._call(self._store._conn.fetch(
            f"SELECT DISTINCT ON (entity_id) entity_id, payload FROM {self._events_table} "
            "WHERE entity_type='scheduler_observation' ORDER BY entity_id, sequence DESC"))
        return {row["entity_id"]: json.loads(row["payload"]) if isinstance(row["payload"], str)
                else dict(row["payload"]) for row in rows}

    def scheduler_policies(self):
        """Read authoritative policies while the caller holds admission lock."""
        rows = self._call(self._store._conn.fetch(
            f"SELECT DISTINCT ON (entity_id) entity_id, payload FROM {self._events_table} "
            "WHERE entity_type='host' AND event_type='HostPolicyChanged' "
            "AND NOT (payload ? '_envelope') "
            "ORDER BY entity_id, sequence DESC"))
        return {row["entity_id"]: json.loads(row["payload"]) if isinstance(row["payload"], str)
                else dict(row["payload"]) for row in rows}

    def stored_envelope_identity(self, event_id: str, actor_id: str):
        """The lookup precedes a required write, so its failure counts as that write's failure."""
        try:
            with self._write_lock:
                self._ensure_store()
                return self._call(self._store.envelope_identity(event_id, actor_id))
        except Exception as exc:
            self._note_failure(exc, f"event {event_id}")
            raise

    def record_source_state(self, state: dict) -> None:
        """Best-effort upsert of per-source ingest state (fabric_event_sources)."""
        import json
        with self._stats_lock:
            skip = time.monotonic() < self._retry_after
            if skip:
                self._dropped += 1
        if skip:
            return
        try:
            with self._write_lock:
                self._ensure_store()
                self._call(self._store._conn.execute(
                    "INSERT INTO fabric_event_sources "
                    "(source_actor, source, last_sequence, last_seen_at, gaps) VALUES ($1,$2,$3,$4,$5) "
                    "ON CONFLICT (source_actor, source) DO UPDATE SET "
                    "last_sequence=EXCLUDED.last_sequence, "
                    "last_seen_at=EXCLUDED.last_seen_at, gaps=EXCLUDED.gaps",
                    state.get("actor") or "", state["source"], state["last_sequence"],
                    _parse_dt(state["last_seen_at"]), json.dumps(state["gaps"])))
        except Exception as exc:
            self._note_failure(exc, f"source state {state.get('source')}")


    def prune_scheduler_observations(self, keep: int) -> None:
        """Delete all but each host's newest ``keep`` scheduler observation rows (readers want only the latest)."""
        try:
            with self._write_lock:
                self._ensure_store()
                self._call(self._store._conn.execute(
                    prune_scheduler_observations_sql(self._events_table), "scheduler_observation", keep))
        except Exception as exc:
            self._note_failure(exc, "retention prune of scheduler_observation")
            raise

    async def _resource_batch(self, conn, cutoff: datetime):
        """Resume by the actor-scoped event ID unique within this partition."""
        from .retention import resource_time

        table = self._events_table
        key = "(COALESCE(actor->>'id',''),event_id)"
        async with conn.transaction(isolation="repeatable_read"):
            saved = await conn.fetchrow(
                "SELECT after_actor, after_id, end_actor, end_id FROM resource_retention_cursor "
                "WHERE event_table=$1 FOR UPDATE", table)
            after = tuple(saved[:2]) if saved else None
            end = tuple(saved[2:]) if saved else None
            predicate = f" AND {key} <= ($1,$2)"
            if after:
                predicate += f" AND {key} > ($3,$4)"
            select = f"""SELECT tableoid, ctid::text, payload->>'occurred_at', source_timestamp, schema_version,
                                COALESCE(actor->>'id',''), event_id
                         FROM {table} WHERE entity_type='resource_usage' AND (schema_version < 2 OR payload - '_envelope' <> '{{}}'::jsonb){predicate}
                         ORDER BY COALESCE(actor->>'id',''), event_id LIMIT 1000"""
            delete = f"""DELETE FROM {table} WHERE entity_type='resource_usage'
                         AND tableoid=$1 AND ctid=ANY($2::text[]::tid[])"""
            if end is None:
                high = await conn.fetchrow(f"""SELECT COALESCE(actor->>'id',''), event_id FROM {table}
                                                WHERE entity_type='resource_usage'
                                                ORDER BY COALESCE(actor->>'id','') DESC, event_id DESC LIMIT 1""")
                if high is None:
                    return 0
                end = tuple(high)
            rows = await conn.fetch(select, *end, *(after or ()))
            # V2 envelopes enforce event-id and source-sequence admission even
            # after replay. Expire only their measurement, retaining the identity.
            # Migration 0046 treats an UPDATE as a structural mutation that
            # invalidates every checkpoint. The recovery feed supports a
            # retention delete followed by an insert, in that order. Keep the
            # pair atomic and preserve all original fields except the payload.
            expired: dict[tuple[int, bool], list[str]] = {}
            for partition, tid, occurred, source, version, _, _ in rows:
                stamp = resource_time(occurred, source)
                if stamp is not None and stamp < cutoff:
                    expired.setdefault((partition, version >= 2), []).append(tid)
            removed = 0
            has_receipts = any(keep for _, keep in expired)
            if has_receipts:
                await conn.execute(f"""CREATE TEMP TABLE resource_receipts ON COMMIT DROP
                                       AS SELECT * FROM {table} WITH NO DATA""")
            for (partition, keep_identity), tids in expired.items():
                if keep_identity:
                    await conn.execute(f"""WITH expired AS ({delete} RETURNING *)
                                           INSERT INTO pg_temp.resource_receipts SELECT * FROM expired""",
                                       partition, tids)
                    continue
                result = await conn.execute(delete, partition, tids)
                removed += int(result.split()[-1])
            if has_receipts:
                # Checkpoint tail admission compares the original digest even when the
                # measurement has expired. Persist only that field from the envelope.
                await conn.execute("""
                    UPDATE pg_temp.resource_receipts SET payload = CASE
                        WHEN jsonb_typeof(payload #> '{_envelope,content_sha256}') = 'string'
                        THEN jsonb_build_object('_envelope', jsonb_build_object(
                            'content_sha256', payload #> '{_envelope,content_sha256}'))
                        ELSE '{}'::jsonb END
                """)
                await conn.execute(f"INSERT INTO {table} SELECT * FROM pg_temp.resource_receipts")
            if len(rows) < 1000 or tuple(rows[-1][-2:]) == end:
                await conn.execute("DELETE FROM resource_retention_cursor WHERE event_table=$1", table)
            else:
                await conn.execute("""
                    INSERT INTO resource_retention_cursor(event_table, after_actor, after_id, end_actor, end_id)
                    VALUES ($1, $2, $3, $4, $5) ON CONFLICT (event_table) DO UPDATE SET
                        after_actor = excluded.after_actor, after_id = excluded.after_id,
                        end_actor = excluded.end_actor, end_id = excluded.end_id
                """, table, *rows[-1][-2:], *end)
        return removed

    async def _resource_maintenance(self, cutoff: datetime):
        import asyncpg

        conn = await asyncpg.connect(self._dsn, timeout=5, command_timeout=5)
        try:
            return await self._resource_batch(conn, cutoff)
        finally:
            await conn.close(timeout=2)

    def prune_events_before(self, entity_type: str, cutoff: datetime) -> int | None:
        """Resource maintenance must never place operational writes into cooldown."""
        if entity_type == "resource_usage":
            with self._maintenance_lock:
                if self._dsn:
                    result = self._run(self._resource_maintenance(cutoff))
                else:
                    with self._write_lock:
                        result = self._run(self._resource_batch(self._store._conn, cutoff))
                return result
        try:
            with self._write_lock:
                self._ensure_store()
                sql = prune_events_sql(self._events_table)
                self._call(self._store._conn.execute(sql, entity_type, cutoff))
        except Exception as exc:
            self._note_failure(exc, f"retention prune of {entity_type}")
            raise
