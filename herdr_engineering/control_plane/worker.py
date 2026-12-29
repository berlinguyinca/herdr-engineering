"""Background worker scaffold (Spec §95): stale leases, health reconcile,
snapshots, artifact GC. Bounded, never raises, runs outside the web frontend."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .artifact_collab_store import CollabGrantStore
from .artifacts import ArtifactStore
from .share_bundle import remove_bundle, remove_state, write_own_projection

log = logging.getLogger(__name__)
LEASE_TTL = 90.0
HOST_TTL = 300.0
ARTIFACT_TTL = 3600.0


SHARE_INTERVAL = 60.0
SHARE_ORPHAN_GRACE = 3600.0  # never touch a share directory modified within this window (in-flight approve)
_TOKEN_DIR = re.compile(r"[0-9a-f]{64}\Z")
_SHARE_DIR = re.compile(r"share_[0-9a-f]{24}\Z")


def _old_real_dirs(directory: Path, pattern: re.Pattern, now: float):
    """Real (non-symlink) subdirectories of ``directory`` whose name matches ``pattern`` and that were last modified
    more than the grace period ago.  Anything else (files, symlinks, odd names) is ignored."""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not pattern.match(name):
            continue
        try:
            info = os.lstat(directory / name)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and now - info.st_mtime > SHARE_ORPHAN_GRACE:
            yield name


async def _sweep_expired(store, shares_root: Path, now: float) -> int:
    expired = 0
    for share in await store.live_expired(datetime.fromtimestamp(now, UTC)):
        share_id = share["share_id"]
        try:
            remove_state(shares_root, share["token_hash"])  # first: the link stops working at once
            await store.mark_revoked(share_id, actor="sweep")
            await store.add_event(share_id, "expired", "sweep", {})
            remove_bundle(shares_root, share_id)
            expired += 1
        except Exception:  # noqa: BLE001 - one bad share must not stop the rest
            log.exception("share expiry sweep failed for %s", share_id)
    return expired


async def _sweep_orphans(store, shares_root: Path, now: float) -> int:
    removed = 0
    token_dirs = list(_old_real_dirs(shares_root / "by-token", _TOKEN_DIR, now))
    bundle_dirs = list(_old_real_dirs(shares_root, _SHARE_DIR, now))
    if not token_dirs and not bundle_dirs:
        return 0
    live = await store.live_token_hashes()  # read after listing: a share approved meanwhile is already protected
    states = await store.known_share_states()
    for name in token_dirs:
        if name not in live:
            try:
                remove_state(shares_root, name)
                removed += 1
            except Exception:  # noqa: BLE001
                log.exception("share orphan token dir %s not removed", name)
    for name in bundle_dirs:
        if states.get(name) not in ("live", "pending"):
            try:
                remove_bundle(shares_root, name)
                removed += 1
            except Exception:  # noqa: BLE001
                log.exception("share orphan bundle %s not removed", name)
    return removed


async def share_housekeeping(store, shares_root: Path, events_path: Path, now: float, *,
                             marker_path: Path | None = None, members=None) -> dict:
    """Expire due shares, ingest the share container's audit events, and remove orphaned projections/bundles."""
    shares_root, events_path = Path(shares_root), Path(events_path)
    result = {"expired": 0, "ingested": 0, "orphans_removed": 0}
    result["expired"] = await _sweep_expired(store, shares_root, now)
    try:
        # reads events.jsonl (and a pending events.jsonl.1) to the end and rotates it past EVENTS_ROTATE_BYTES:
        # share-public drops lines once the file reaches its cap, so an unrotated file would silence audit
        # ``members`` (actor -> member id) lets ``claimed`` events through for approved members only
        extra = {} if members is None else {"members": members}
        result["ingested"] = await store.ingest_and_rotate_events(events_path, marker_path=marker_path, now=now, **extra)
    except Exception:  # noqa: BLE001
        log.exception("share events ingest failed")
    try:
        result["orphans_removed"] = await _sweep_orphans(store, shares_root, now)
    except Exception:  # noqa: BLE001
        log.exception("share orphan sweep failed")
    return result


class ShareHousekeeper:
    """Runs ``share_housekeeping`` at most once per ``interval`` seconds; never raises out of the worker pass."""

    def __init__(self, shares_root, events_dir, marker_dir, *, interval: float = SHARE_INTERVAL, clock=time.time,
                 member_runtime=None):
        self.shares_root, self.events_dir, self.marker_dir = Path(shares_root), Path(events_dir), Path(marker_dir)
        self.interval, self._clock = interval, clock
        self.member_runtime = member_runtime      # ``MemberRuntime`` or None: without it no claim is kept
        self._last: float | None = None

    async def _claim_resolver(self):
        """actor -> member id from the fresh member directory, or None when members are off (claims are then dropped)."""
        rt = self.member_runtime
        if rt is None or not getattr(rt, "enabled", False):
            return None
        import asyncio

        from .artifact_member_intents import load_directory
        from .artifact_members import claim_resolver
        directory = await asyncio.to_thread(load_directory, rt)
        return claim_resolver(directory, rt.group)

    async def tick(self, conn) -> dict | str:
        from .artifact_shares import ShareStore
        now = self._clock()
        if self._last is not None and now - self._last < self.interval:
            return "skipped"
        self._last = now
        try:
            try:
                self.marker_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                log.exception("share marker dir %s not creatable", self.marker_dir)
            store = conn if hasattr(conn, "live_expired") else ShareStore(conn)
            extra = {}
            resolver = await self._claim_resolver()
            if resolver is not None:
                extra["members"] = resolver
            return await share_housekeeping(store, self.shares_root, self.events_dir / "events.jsonl", now,
                                            marker_path=self.marker_dir / "events.marker.json", **extra)
        except Exception:  # noqa: BLE001
            log.exception("share housekeeping failed")
            return "error"


ANNOTATION_INTERVAL = 15.0
ANNOTATION_MAX_BACKOFF = 300.0
ANNOTATION_OVERLAP = timedelta(minutes=1)    # ``updated_at`` is the START of the writing transaction: read with margin
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_APPLIED = frozenset({"inserted", "edited", "withdrawn"})


class AnnotationHousekeeper:
    """Ingests the share container's ``annotations.jsonl``, rewrites the viewers' projections of the touched shares and
    hands the touched artifacts' open annotations to the (one, shared) collaborator mirror; never raises out of the
    worker pass.

    * ``mirror`` is the worker's single ``CollabMirror`` (a second instance would have its own per-artifact locks and
      could race ``remove``/``sync``); without one the mirror step is skipped.
    * The first tick after start treats every annotation as touched; later ticks read ``touched_since`` with an overlap
      margin (a superset is harmless: projections and publishes are idempotent).
    * A projection that failed keeps the window open for the next tick; a failed mirror publish is retried with
      capped backoff from ``_dirty_artifacts`` and never holds that window."""

    def __init__(self, shares_root, events_dir, marker_dir, settings: dict, *, owner_emails, mirror=None,
                 interval: float = ANNOTATION_INTERVAL, clock=time.time):
        self.shares_root, self.events_dir, self.marker_dir = Path(shares_root), Path(events_dir), Path(marker_dir)
        self.settings, self.owner_emails = settings, frozenset(owner_emails)
        self.mirror, self.interval, self._clock = mirror, interval, clock
        self._last: float | None = None
        self._since: datetime | None = None
        self._dirty_artifacts: set[str] = set()
        self._backoff: dict[str, tuple[float, int]] = {}

    async def tick(self, conn) -> dict | str:
        if not self.settings["enabled"]:
            return "disabled"
        now = self._clock()
        if self._last is not None and now - self._last < self.interval:
            return "skipped"
        self._last = now
        try:
            return await self._tick(conn, now)
        except Exception:  # noqa: BLE001
            log.exception("annotation housekeeping failed")
            return "error"

    async def _tick(self, conn, now: float) -> dict:
        from .artifact_annotations import AnnotationStore
        from .artifact_shares import EVENTS_ROTATE_BYTES, ROTATED_GRACE_SECONDS
        from .jsonl_ingest import JsonlIngestor
        store = AnnotationStore(conn)
        started = await conn.fetchval("SELECT now()")
        try:
            self.marker_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("annotation marker dir %s not creatable", self.marker_dir)
        settings = self.settings

        async def put(c, record, key) -> bool:
            outcome = await store.ingest(
                c, record, key, owner_emails=self.owner_emails, per_user_per_day=settings["per_user_per_day"],
                max_per_share=settings["max_per_share"], max_comment_chars=settings["max_comment_chars"])
            return outcome in _APPLIED

        ingested = 0
        try:
            ingested = await JsonlIngestor(conn, parse_line=store.parse_line, store=put, max_line_bytes=65536
                                           ).ingest_and_rotate(
                self.events_dir / "annotations.jsonl", self.marker_dir / "annotation.marker.json",
                rotate_bytes=EVENTS_ROTATE_BYTES, now=now, grace=ROTATED_GRACE_SECONDS)
        except Exception:  # noqa: BLE001
            log.exception("annotation ingest failed")
        since = _EPOCH if self._since is None else self._since - ANNOTATION_OVERLAP
        shares, artifacts = await store.touched_since(since)
        projected, failed = 0, False
        for share_id in sorted(shares):
            try:
                await self._project(conn, store, share_id)
                projected += 1
            except Exception:  # noqa: BLE001
                failed = True
                log.exception("annotation projection of %s failed", share_id)
        published = await self._publish(store, artifacts, now)
        if not failed:
            self._since = started
        return {"ingested": ingested, "projected": projected, "published": published}

    async def _publish(self, store, touched: set[str], now: float) -> int:
        """Mirror step: every touched artifact joins ``_dirty_artifacts``; the whole set is retried each tick (an
        artifact in backoff waits) and an artifact leaves it only after a successful publish.  Never holds the
        projection window."""
        if self.mirror is None:
            return 0
        fresh = self.mirror.take_new_heads()            # a new head.json is the moment to publish: no waiting
        for artifact_id in fresh:
            self._backoff.pop(artifact_id, None)
        self._dirty_artifacts |= touched | fresh
        published = 0
        for artifact_id in sorted(self._dirty_artifacts):
            if now < self._backoff.get(artifact_id, (0.0, 0))[0]:   # (the overlap margin re-touches: no reset)
                continue
            try:
                written = await self.mirror.publish_annotations(artifact_id, await store.open_for_agents(artifact_id))
                if not written:                       # not mirrored (yet): pending, retried with the same backoff
                    failures = self._backoff.get(artifact_id, (0.0, 0))[1] + 1
                    self._backoff[artifact_id] = (now + min(self.interval * 2 ** failures, ANNOTATION_MAX_BACKOFF),
                                                  failures)
                    continue
            except Exception as exc:  # noqa: BLE001
                failures = self._backoff.get(artifact_id, (0.0, 0))[1] + 1
                delay = min(self.interval * 2 ** failures, ANNOTATION_MAX_BACKOFF)
                self._backoff[artifact_id] = (now + delay, failures)
                log.warning("annotation mirror publish of %s failed (%s); retry in %.0fs",
                            artifact_id, type(exc).__name__, delay)
                continue
            self._dirty_artifacts.discard(artifact_id)
            self._backoff.pop(artifact_id, None)
            published += 1
        return published

    async def _project(self, conn, store, share_id: str) -> None:
        own = await store.own_rows(share_id)
        authors = {r["author_identity"] for r in await conn.fetch(
            "SELECT DISTINCT author_identity FROM artifact_annotations WHERE share_id = $1", share_id)}
        for identity in sorted(authors | set(own)):          # an author whose rows are all withdrawn gets an empty file
            write_own_projection(self.shares_root, share_id, identity, own.get(identity, []))


class ArtifactReconciler:
    """Runs the artifact registry's idempotent repair pass (``reconcile``: orphan blobs marked, expired uploads closed,
    held tombstones purged) at most once per ``interval`` seconds; never raises out of the worker pass.

    The worker has no graph emitter, so lineage re-emission (``emit``) is not part of this scheduled pass; whatever holds
    an emitter can still call ``reconcile(emit=...)``."""

    def __init__(self, store_factory, *, interval: float = 300.0, grace_seconds: float = 60.0,
                 orphan_ttl_seconds: float = 24 * 3600.0, limit: int = 100, clock=time.time):
        self.store_factory, self.interval, self._clock = store_factory, interval, clock
        self.kwargs = {"grace_seconds": grace_seconds, "orphan_ttl_seconds": orphan_ttl_seconds, "limit": limit}
        self._last: float | None = None

    async def tick(self, conn) -> dict | str:
        now = self._clock()
        if self._last is not None and now - self._last < self.interval:
            return "skipped"
        self._last = now
        try:
            return await self.store_factory(conn).reconcile(**self.kwargs)
        except Exception:  # noqa: BLE001
            log.exception("artifact reconcile failed")
            return "error"


async def _run_artifact_job_pass(conn, *, worker_id: str,
                                 runner, max_jobs: int = 1) -> dict:
    # Claim and mark running atomically; release the row lock before rendering.
    completed = failed = claimed = 0
    if max_jobs > 0:
        # Execution proves this identity exists, not its fleet health or policy.
        await conn.execute(
            "INSERT INTO hosts (host_id, hostname) VALUES ($1,$2) "
            "ON CONFLICT (host_id) DO NOTHING", worker_id, socket.gethostname())
    for _ in range(max(0, max_jobs)):
        job = await conn.fetchrow(
            "WITH candidate AS ("
            "SELECT job_id FROM artifact_build_jobs WHERE status='queued' "
            "ORDER BY created_at, job_id FOR UPDATE SKIP LOCKED LIMIT 1) "
            "UPDATE artifact_build_jobs AS jobs SET status='running', assigned_host_id=$1, "
            "started_at=now() FROM candidate WHERE jobs.job_id=candidate.job_id "
            "RETURNING jobs.*", worker_id)
        if job is None:
            break
        claimed += 1
        job_id = job["job_id"]
        try:
            result = await runner(dict(job))
            updated = await conn.execute(
                "UPDATE artifact_build_jobs SET status='completed', result_version_id=$1, "
                "completed_at=now() WHERE job_id=$2 AND status='running' "
                "AND assigned_host_id=$3", result["version_id"], job_id, worker_id)
            completed += int(updated == "UPDATE 1")
        except Exception as exc:  # noqa: BLE001 - durable failure state is required
            updated = await conn.execute(
                "UPDATE artifact_build_jobs SET status='failed', error=$1::jsonb, "
                "completed_at=now() WHERE job_id=$2 AND status='running' "
                "AND assigned_host_id=$3",
                json.dumps({"message": str(exc),
                            **({"code": exc.code} if getattr(exc, "code", None) else {})}),
                job_id, worker_id)
            failed += int(updated == "UPDATE 1")
    return {"artifact_jobs_claimed": claimed,
            "artifact_jobs_completed": completed,
            "artifact_jobs_failed": failed}


async def run_one_pass(conn, *, mission_store=None, session_store=None,
                       service_store=None, host_store=None,
                       snapshot_store=None, artifact_store=None,
                       lease_ttl=LEASE_TTL, host_ttl=HOST_TTL,
                       artifact_ttl=ARTIFACT_TTL, worker_id=None,
                       artifact_job_runner=None, max_artifact_jobs=1,
                       inspector_snapshotter=None, fabric_compactor=None,
                       share_housekeeper=None, artifact_reconciler=None,
                       annotation_housekeeper=None,
                       inspector_archiver=None,
                       isolate_steps: bool = False, on_step=None) -> dict:
    """One pass over every step. With ``isolate_steps`` a step that raises is logged and recorded under
    ``step_errors`` and the other steps still run (a pass abandons at once if the connection is closed); without it the
    first exception propagates. ``on_step`` is called at the start and after every step (the worker's heartbeat)."""
    summary: dict[str, Any] = {}
    step_errors: dict[str, str] = {}

    async def step(name, fn):
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001 - one broken step must not stop the others
            if not isolate_steps or (conn is not None and conn.is_closed()):
                raise
            log.warning("worker step %s failed: %s: %s", name, type(exc).__name__, exc)
            step_errors[name] = f"{type(exc).__name__}: {exc}"
        if on_step is not None:
            on_step()

    if on_step is not None:
        on_step()

    # Stale services -> unavailable (never delete).
    stale_services = []
    summary["stale_services"] = stale_services

    async def stale_services_step():
        if service_store is not None:
            for svc in await service_store.list():
                last = svc.get("last_seen")
                if last is None:
                    continue
                if datetime.now(UTC) - last > timedelta(seconds=lease_ttl) \
                        and svc.get("health") != "unavailable" \
                        and svc.get("status") != "stopped":
                    await service_store.update_health(svc["service_id"], "unavailable")
                    stale_services.append(svc["service_id"])
    await step("stale_services", stale_services_step)

    # Stale hosts -> unavailable (never delete).
    stale_hosts = []
    summary["stale_hosts"] = stale_hosts

    async def stale_hosts_step():
        if host_store is not None:
            rows = await host_store.fetch("SELECT host_id, last_heartbeat FROM hosts")
            for row in rows:
                hb = row.get("last_heartbeat")
                if hb is None:
                    continue
                if datetime.now(UTC) - hb > timedelta(seconds=host_ttl):
                    await host_store.execute(
                        "UPDATE hosts SET status='unavailable' WHERE host_id=$1",
                        row["host_id"])
                    stale_hosts.append(row["host_id"])
    await step("stale_hosts", stale_hosts_step)

    # Snapshots for active missions.
    summary["snapshots"] = 0

    async def snapshots_step():
        if mission_store is not None and snapshot_store is not None:
            for m in await mission_store.list(status="active"):
                await snapshot_store.save("mission", m["mission_id"],
                                          dict(m), sequence=0)
                summary["snapshots"] += 1
    await step("snapshots", snapshots_step)

    # Artifact GC: Phase 1 scaffold only; real reachability GC in Phase 5.
    summary["artifact_gc"] = 0
    summary.update({"artifact_jobs_claimed": 0,
                    "artifact_jobs_completed": 0,
                    "artifact_jobs_failed": 0})

    async def artifact_jobs_step():
        if conn is not None and worker_id and artifact_job_runner is not None:
            summary.update(await _run_artifact_job_pass(
                conn, worker_id=worker_id, runner=artifact_job_runner,
                max_jobs=max_artifact_jobs))
    await step("artifact_jobs", artifact_jobs_step)

    for key, name, ticker in (("inspector_snapshot", "inspector_snapshotter", inspector_snapshotter),
                              ("fabric_compaction", "fabric_compactor", fabric_compactor),
                              ("inspector_archive", "inspector_archiver", inspector_archiver),
                              ("share_housekeeping", "share_housekeeper", share_housekeeper),
                              ("annotation_housekeeping", "annotation_housekeeper", annotation_housekeeper),
                              ("artifact_reconcile", "artifact_reconciler", artifact_reconciler)):
        if conn is not None and ticker is not None:
            async def tick_step(key=key, ticker=ticker):
                summary[key] = await ticker.tick(conn)
            await step(name, tick_step)
    if step_errors:
        summary["step_errors"] = step_errors
    return summary


# Shutdown budget (seconds): stop_grace_period in deploy/control-plane/compose.yaml must cover all of it plus a margin.
PASS_GRACE_SECONDS = 20.0         # a pass running at stop may finish this long
UNWIND_SECONDS = 5.0              # then an abandoned pass gets this long to react to its cancellation
BRIDGE_TEARDOWN_SECONDS = 5.0     # the collab bridge's teardown (cli.py) is waited for this long
CONNECTION_CLOSE_SECONDS = 2.0    # closing a postgres connection
BACKOFF_CAP = 120.0               # longest wait between attempts while postgres is unreachable


class WorkerGaveUp(RuntimeError):
    """The worker failed ``max_failed_passes`` passes in a row; the caller exits non-zero so the supervisor restarts it."""


async def _connection_alive(conn) -> bool:
    if conn is None or conn.is_closed():
        return False
    try:
        await conn.fetchval("SELECT 1", timeout=5)
        return True
    except Exception:  # noqa: BLE001 - any failure of the probe means the link is unusable
        return False


async def _discard(conn) -> None:
    if conn is None:
        return
    try:
        await asyncio.wait_for(conn.close(timeout=2), 5)
    except Exception:  # noqa: BLE001 - a dead connection may refuse to close cleanly
        conn.terminate()


class ArtifactActivity:
    """Per-process claim progress, independent of the general worker liveness probe."""

    def __init__(self, heartbeat: Path | None):
        self.heartbeat = heartbeat
        self.last_claim: str | None = None

    def record(self, *, enabled: bool, claimed: int, failed: bool) -> None:
        if self.heartbeat is None:
            return
        from .collab_bridge_files import atomic_write_json

        now = datetime.now(UTC).isoformat()
        state = "idle" if enabled else "disabled"
        if claimed:
            self.last_claim = now
            state = "claimed"
        if failed:
            state = "error"
        try:
            atomic_write_json(self.heartbeat.parent, self.heartbeat.name + ".artifacts.json",
                              {"checked_at": now, "state": state, "last_claim": self.last_claim}, mode=0o600)
        except (OSError, ValueError) as exc:
            log.warning("artifact worker heartbeat could not be written: %s", exc)


def _touch(heartbeat: Path | None) -> None:
    if heartbeat is None:
        return
    try:
        Path(heartbeat).touch()
    except OSError as exc:
        log.warning("worker heartbeat not written: %s", exc)


async def _guarded_pass(conn, stop: asyncio.Event, grace: float, unwind: float, stores: dict) -> dict | None:
    """One pass; returns its summary, or None when it was abandoned. A stop requested mid-pass lets it finish for
    ``grace`` seconds, then abandons it; the abandoned pass gets ``unwind`` seconds to react to its cancellation."""
    task = asyncio.ensure_future(run_one_pass(conn, isolate_steps=True, **stores))
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            await asyncio.wait({task}, timeout=grace)
            if not task.done():
                log.warning("worker stopping: abandoned a pass still running after %.0fs", grace)
                return None
        if task.done() and not task.cancelled():
            return task.result()
        return None
    finally:
        stopped.cancel()
        if not task.done():
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=unwind)
            if not done:
                log.warning("worker stopping: the abandoned pass did not unwind within %.0fs; leaving it", unwind)
        if task.done() and not task.cancelled():
            task.exception()        # retrieved, so an abandoned pass that failed late is not reported as never-awaited


async def _journal_maintenance(connect, tickers: dict) -> None:
    """Keep snapshot, compaction and archive sequential on their own short-lived connection."""
    conn = None
    try:
        conn = await connect()
        await run_one_pass(conn, isolate_steps=True, **tickers)
    except Exception as exc:
        log.warning("journal maintenance failed (%s), retrying next pass", type(exc).__name__)
    finally:
        await _discard(conn)


async def run_worker(conn, *, interval: float = 30.0, stop: asyncio.Event | None = None,
                     connect=None, rebind=None, max_failed_passes: int | None = None,
                     backoff_base: float = 1.0, backoff_cap: float = BACKOFF_CAP,
                     pass_grace: float = PASS_GRACE_SECONDS, unwind: float = UNWIND_SECONDS,
                     heartbeat: Path | None = None, **stores) -> None:
    """Run passes until ``stop``.

    Steps inside a pass are isolated: one that raises is logged and the others still run, and only a lost or unreachable
    database counts as a failed pass. With ``connect`` (an async factory) the connection is probed before every pass and
    replaced when it is closed or the probe fails; ``rebind(conn)`` returns the stores that hold the connection, rebuilt on
    it. Consecutive connection failures back off exponentially (``backoff_base`` doubling up to ``backoff_cap``, never
    below ``interval``); ``max_failed_passes`` in a row raises WorkerGaveUp. ``heartbeat`` is touched after a successful
    probe, at the start of a pass and after every step, so a long single step does not look like a wedged worker.
    With ``connect`` the worker owns the current connection and closes it on every exit."""
    stop = stop or asyncio.Event()
    failed = 0

    # A cold snapshot can take hours. Never hold the claim loop behind it or
    # overlap two passes on the same mutable shadow. Single-connection callers
    # and --once retain synchronous maintenance.
    journal = {}
    maintenance = None
    if connect is not None:
        for key in ("inspector_snapshotter", "fabric_compactor", "inspector_archiver"):
            if stores.get(key) is not None:
                journal[key] = stores.pop(key)

    activity = ArtifactActivity(heartbeat)

    def beat() -> None:
        _touch(heartbeat)

    try:
        while not stop.is_set():
            delay = interval
            try:
                if connect is not None:
                    if conn is None or conn.is_closed():
                        conn = await connect()
                        if rebind is not None:
                            stores.update(rebind(conn))
                    elif not await _connection_alive(conn):
                        raise ConnectionError("the postgres connection failed its probe")
                summary = await _guarded_pass(conn, stop, pass_grace, unwind, {**stores, "on_step": beat})
                if stop.is_set():
                    break
                if summary and summary.get("step_errors") and connect is not None and not await _connection_alive(conn):
                    raise ConnectionError("the postgres connection was lost during the pass")
                if summary:
                    activity.record(
                        enabled=bool(conn is not None and stores.get("worker_id")
                                     and stores.get("artifact_job_runner") is not None
                                     and stores.get("max_artifact_jobs", 1) > 0),
                        claimed=summary.get("artifact_jobs_claimed", 0),
                        failed="artifact_jobs" in summary.get("step_errors", {}),
                    )
                if journal and (maintenance is None or maintenance.done()):
                    maintenance = asyncio.create_task(_journal_maintenance(connect, journal), name="journal-maintenance")
                if failed:
                    log.warning("worker recovered after %d failed pass(es)", failed)
                failed = 0
                beat()
            except Exception as exc:  # bounded: never crash the worker on one bad pass
                if connect is None:
                    log.exception("worker pass failed: %s", exc)
                    delay = interval
                else:
                    failed += 1
                    if failed == 1:
                        log.exception("worker could not run a pass: %s", exc)
                    else:
                        log.warning("worker could not run a pass (%d in a row): %s: %s", failed, type(exc).__name__, exc)
                    if conn is not None:
                        log.warning("worker lost its postgres connection; reconnecting")
                        await _discard(conn)
                        conn = None
                    if max_failed_passes is not None and failed >= max_failed_passes:
                        log.error("worker giving up after %d consecutive connection failures", failed)
                        raise WorkerGaveUp(f"{failed} consecutive connection failures") from exc
                    delay = max(interval, min(backoff_cap, backoff_base * 2 ** (failed - 1)))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                continue
    finally:
        if maintenance is not None and not maintenance.done():
            maintenance.cancel()
            done, _ = await asyncio.wait({maintenance}, timeout=unwind)
            if not done:
                log.warning("journal maintenance did not unwind before shutdown")
        if connect is not None:
            await _discard(conn)


# ----------------------------------------------------------------------------------------------------------------------
# The collaborator bridge loop (plan 3, Task 9)
# ----------------------------------------------------------------------------------------------------------------------

BRIDGE_RECONNECT = 5.0


class _ConnPool:
    """A small lazy pool of ``size`` connections made by ``connect``.

    A connection is opened on first use. One that was in use when an exception passed through (or that reports itself
    closed) is closed and replaced on the next use, so a broken connection never goes back into the pool."""

    def __init__(self, connect, size: int):
        self._connect = connect
        self._slots: asyncio.Queue = asyncio.Queue()
        for _ in range(size):
            self._slots.put_nowait(None)
        self._open: list = []
        self._closed = False

    def acquire(self):
        return _PoolLease(self)

    async def _take(self):
        slot = await self._slots.get()
        try:
            if slot is None or slot.is_closed():
                slot = await self._connect()
                self._open = [c for c in self._open if not c.is_closed()]
                self._open.append(slot)
            return slot
        except BaseException:
            self._slots.put_nowait(None)
            raise

    async def _give(self, conn, ok: bool) -> None:
        if ok and not self._closed and not conn.is_closed():
            self._slots.put_nowait(conn)
            return
        self._slots.put_nowait(None)
        await _close_quietly(conn)

    async def aclose(self) -> None:
        self._closed = True
        while self._slots.qsize():
            conn = self._slots.get_nowait()
            if conn is not None:
                await _close_quietly(conn)
        for conn in self._open:
            if not conn.is_closed():
                await _close_quietly(conn)


class _PoolLease:
    def __init__(self, pool: _ConnPool):
        self._pool, self._conn = pool, None

    async def __aenter__(self):
        self._conn = await self._pool._take()
        return self._conn

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self._pool._give(self._conn, exc_type is None)


async def _close_quietly(conn) -> None:
    try:
        await conn.close()
    except Exception:  # noqa: BLE001 - a connection that will not close cleanly is dropped
        pass


class CollabBridgeLoop:
    """The fast side of the collaborator bridge: up to four independent tasks beside the 30 s worker pass.
    The optional fourth, **members**, rewrites the member views and sweeps disabled members every ``members_every`` and
    at once when the grants task saw a grant change (``notify_members``).

    * **grants** (own connection, every ``interval``): refreshes the shared retraction gate every
      ``retractions_every``, resolves invite grants from the fresh ``agents.json`` and publishes ``grants.json``
      (``heartbeat``). It never awaits a mirror refresh, so a revoke reaches ``grants.json`` within about ``interval``
      and the file stays fresh whatever the mirror or the applier are doing.
    * **mirror** (own connection): ``mirror.sync`` every ``mirror_every``, at once for artifacts whose grants changed
      or whose post-commit refresh failed, then the staging and result sweeps. A slow refresh delays only this task.
    * **applier** (a dedicated scan connection plus a pool for the lanes): ``applier.tick`` every ``interval``.

    ``agents.json`` is written by the bridge in collab-public, not here. Each task logs its own exceptions (type only)
    and reconnects after ``reconnect_delay`` (5 s); a failing task never stops the others. The gate, limits and clock
    are the mirror's and the applier's own (one of each, built by the caller)."""

    def __init__(self, dsn_connect, mirror, applier, *, interval: float = 1.0, mirror_every: float = 30.0,
                 retractions_every: float = 30.0, heartbeat: float = 30.0, sweep_every: float | None = None,
                 reconnect_delay: float = BRIDGE_RECONNECT, close_timeout: float = 10.0,
                 members_publisher=None, members_every: float = 60.0):
        self.dsn_connect, self.mirror, self.applier = dsn_connect, mirror, applier
        self.members_publisher, self.members_every = members_publisher, members_every
        self.interval, self.mirror_every, self.retractions_every = interval, mirror_every, retractions_every
        self.heartbeat = heartbeat
        self.sweep_every = mirror_every if sweep_every is None else sweep_every
        self.reconnect_delay, self.close_timeout = reconnect_delay, close_timeout
        self.gate = applier.gate
        self.rustfs = mirror.rustfs
        self._force: set[str] = set()                    # artifacts the grants task saw change, for the mirror task
        self._members_wake: asyncio.Event | None = None  # set by notify_members; bound to the running loop lazily

    # -- lifecycle ----------------------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        pool = _ConnPool(self.dsn_connect, self.mirror.limits.apply_concurrency + 1)
        tasks = [asyncio.create_task(self._supervise(name, body, stop, pool), name=name) for name, body in (
            ("collab-grants", self._grants), ("collab-mirror", self._mirror), ("collab-applier", self._applier),
            *((("collab-members", self._members),) if self.members_publisher is not None else ()))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self.applier.aclose(self.close_timeout)
            finally:
                await pool.aclose()
                self.mirror.close()

    async def _supervise(self, name: str, body, stop: asyncio.Event, pool: _ConnPool) -> None:
        while not stop.is_set():
            conn = None
            try:
                conn = await self.dsn_connect()
                await body(conn, stop, pool)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - logged by type only: a message may carry a DSN
                log.warning("collab bridge %s task failed (%s); reconnecting in %.0fs", name, type(exc).__name__,
                            self.reconnect_delay)
            finally:
                if conn is not None:
                    await _close_quietly(conn)
            await self._wait(stop, self.reconnect_delay)

    @staticmethod
    async def _wait(stop: asyncio.Event, seconds: float) -> None:
        """Sleep ``seconds``, or less when ``stop`` is set."""
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    # -- members ------------------------------------------------------------------------------------------------
    def notify_members(self) -> None:
        """Ask the members task for an early pass (a grant changed, so the views may be out of date). Loop thread only."""
        if self._members_wake is not None:
            self._members_wake.set()

    async def _members(self, conn, stop: asyncio.Event, _pool) -> None:
        """Every ``members_every`` or when notified: rewrite the member views and revoke the shares of members no longer
        admitted."""
        if self._members_wake is None:
            self._members_wake = asyncio.Event()
        wake = self._members_wake
        while not stop.is_set():
            wake.clear()
            await self.members_publisher(conn)
            waiting = {asyncio.ensure_future(stop.wait()), asyncio.ensure_future(wake.wait())}
            try:
                await asyncio.wait(waiting, timeout=self.members_every, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in waiting:
                    task.cancel()

    # -- grants -------------------------------------------------------------------------------------------------
    async def _grants(self, conn, stop: asyncio.Event, _pool) -> None:
        store = ArtifactStore(conn, self.rustfs)
        grants = CollabGrantStore(conn)
        loaded: float | None = None
        while not stop.is_set():
            now = self.mirror.clock()
            if loaded is None or now - loaded >= self.retractions_every or now < loaded:
                try:
                    self.gate.load_retractions(await store.load_retractions())
                    loaded = now
                except Exception as exc:  # noqa: BLE001 - keep the last good gate; retry on the next pass
                    log.warning("collab bridge: retraction refresh failed (%s)", type(exc).__name__)
            if loaded is None:                      # fail closed: never publish with a gate that never loaded
                await self._wait(stop, self.interval)
                continue
            try:
                joins = await self.mirror.run_on_grants_thread(self._invite_joins)
                if joins:
                    await grants.resolve_invite_grants(joins)
            except Exception as exc:  # noqa: BLE001 - an invite problem must never hold back a revoke
                log.warning("collab bridge: invite grants failed (%s)", type(exc).__name__)
            published = await self.mirror.publish_grants(grants, store, heartbeat=self.heartbeat, gate=self.gate)
            if published.changed:
                self._force |= published.changed           # the mirror task syncs them on its next pass
                self.notify_members()                      # and the member views (shared with me) are redone now
            await self._wait(stop, self.interval)

    def _invite_joins(self) -> dict[str, dict]:
        """invite id -> {agent_id, hard_expiry} for the active agents of a fresh ``agents.json``; blocking."""
        agents = self.applier.fresh_feed_agents()
        joins: dict[str, dict] = {}
        for agent_id, row in (agents or {}).items():
            if isinstance(row, dict) and row.get("status") == "active" and isinstance(row.get("join_id"), str):
                joins[row["join_id"]] = {"agent_id": agent_id, "hard_expiry": row.get("hard_expiry")}
        return joins

    # -- mirror -------------------------------------------------------------------------------------------------
    async def _mirror(self, conn, stop: asyncio.Event, _pool) -> None:
        store = ArtifactStore(conn, self.rustfs)
        grants = CollabGrantStore(conn)
        last_sync: float | None = None
        last_sweep: float | None = None
        while not stop.is_set():
            now = self.mirror.clock()
            force, self._force = self._force | self.applier.take_mirror_force(), set()
            if force or last_sync is None or now - last_sync >= self.mirror_every or now < last_sync:
                try:
                    await self.mirror.sync(store, gate=self.gate, force=force, grants=grants)
                except BaseException:
                    self._force |= force                  # not lost: the next pass (after the reconnect) retries
                    raise
                last_sync = now
            if last_sweep is None or now - last_sweep >= self.sweep_every or now < last_sweep:
                last_sweep = now
                await self._sweeps(conn, grants)
            await self._wait(stop, self.interval)

    async def _sweeps(self, conn, grants: CollabGrantStore) -> None:
        """Staging sweep (only with a fresh ``agents.json``) and result sweep. ANY exception is logged by type."""
        try:
            agents = await asyncio.to_thread(self.applier.fresh_feed_agents)
            if agents is not None:
                await self.applier.sweep_staging(conn, agents=agents, grants=await grants.live_grants())
        except Exception as exc:  # noqa: BLE001 - e.g. RecursionError: a sweep never kills the task
            log.warning("collab bridge: staging sweep failed (%s)", type(exc).__name__)
        try:
            await self.applier.sweep_results()
        except Exception as exc:  # noqa: BLE001
            log.warning("collab bridge: result sweep failed (%s)", type(exc).__name__)

    # -- applier ------------------------------------------------------------------------------------------------
    async def _applier(self, _conn, stop: asyncio.Event, pool: _ConnPool) -> None:
        # the scan runs on its own connection and never waits for a lane's (see the applier's docstring); the pool
        # holds one connection per lane plus one for the post-commit mirror refresher. The scan connection comes from
        # a one-connection pool that replaces a connection that died or failed (a Postgres restart, an idle kill), so
        # intake recovers by itself and the lanes, grants and mirror tasks never notice.
        scan = _ConnPool(self.dsn_connect, 1)
        wait = min(self.interval, 0.5)
        try:
            while not stop.is_set():
                await self.applier.tick(pool.acquire, scan_acquire=scan.acquire, wait=wait)
                await self._wait(stop, self.interval)
        finally:
            await scan.aclose()
