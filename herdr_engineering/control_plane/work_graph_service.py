"""Synchronous facade over the async Work Graph store, plus the HTTP-neutral request handler (unified workspace P02).

``WorkGraphService`` runs the asyncpg pool, the projection worker and every query on one dedicated event loop (the
``bridge._LoopRunner`` pattern) so the threaded HTTP server can call it.  ``handle`` maps one request (already
authenticated, with the graph principal) to ``(status, body, headers)``; both front doors (keyed ``/api/v1/graph/work/*``
and the HCN ``graph/work/*``) call it, so they cannot drift.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from typing import Any

from . import workspace_contracts as wc
from .work_graph_store import SnapshotRequired, WorkGraphStore, init_connection
from .work_graph_sync import PgSources, WorkGraphReconciler, WorkGraphWorker

log = logging.getLogger(__name__)


class Unavailable(RuntimeError):
    """No usable database (collab-only mode, migration not applied)."""


class WorkGraphService:
    def __init__(self, dsn: str | None, *, artifact_ok: Callable[[Mapping[str, Any], str], bool] | None = None,
                 interval: float = 5.0, autostart: bool = True) -> None:
        self.dsn = dsn
        self.artifact_ok = artifact_ok
        self.interval = interval
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._connect_lock = asyncio.Lock()
        self._pool = None
        self.store: WorkGraphStore | None = None
        self.worker: WorkGraphWorker | None = None
        self._task = None
        self._error: str | None = None
        if autostart and dsn:
            self._task = self._submit(self._boot())

    # ---- lifecycle ---------------------------------------------------------------------------------------------
    def _submit(self, coro):
        # Closing the service and scheduling its last request share a boundary.
        with self._lock:
            if self._closed:
                coro.close()
                raise Unavailable("work graph closed")
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = threading.Thread(target=self._serve, args=(self._loop,),
                                                name="herdr-work-graph-loop", daemon=True)
                self._thread.start()
            return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _serve(self, loop):
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(self._shutdown())
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
                asyncio.set_event_loop(None)

    async def _shutdown(self):
        if self.worker:
            self.worker.stop()
        # This loop belongs only to this service. Cancel pending requests
        # before closing their pool so checked-out connections can return.
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self._pool is not None:
            try:
                await asyncio.wait_for(self._pool.close(), timeout=8)
            except Exception as exc:
                log.warning("work graph pool close failed (%s)", type(exc).__name__)
                self._pool.terminate()
            self._pool = None
        self.store = None

    def _run(self, coro, timeout: float = 60.0):
        try:
            return self._submit(coro).result(timeout)
        except CancelledError as exc:
            raise Unavailable("work graph request cancelled") from exc

    async def _connect(self) -> None:
        async with self._connect_lock:
            if self.store is None:
                await self._open_pool()

    async def _open_pool(self) -> None:
        import asyncpg
        pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=6, init=init_connection, command_timeout=30)
        try:
            if not await pool.fetchval("SELECT to_regclass('wg_entity') IS NOT NULL"):
                raise Unavailable("work graph tables are not migrated (apply migration 0034)")
            store = WorkGraphStore(pool, artifact_ok=self.artifact_ok)
        except BaseException:
            pool.terminate()
            raise
        self._pool, self.store = pool, store

    async def _boot(self) -> None:
        try:
            await self._connect()
            self.worker = WorkGraphWorker(self.store, PgSources(self._pool), interval=self.interval)
            await self.worker.run()
        except Exception as exc:                                      # noqa: BLE001
            self._error = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("work graph unavailable: %s", self._error)

    def available(self) -> bool:
        return not self._closed and self.store is not None

    def close(self) -> None:
        with self._lock:
            thread = self._thread
            if not self._closed:
                self._closed = True
                if self._loop is not None:
                    self._loop.call_soon_threadsafe(self._loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)
            if thread.is_alive():
                log.warning("work graph shutdown still in progress")

    def _store(self) -> WorkGraphStore:
        if self._closed:
            raise Unavailable("work graph closed")
        if self.store is None:
            if self.dsn and self._error is None:
                try:
                    self._run(self._connect())
                except Exception as exc:                              # noqa: BLE001
                    self._error = f"{type(exc).__name__}: {exc}"[:200]
        store = self.store
        if self._closed:
            raise Unavailable("work graph closed")
        if store is None:
            raise Unavailable(self._error or "no database configured (control_plane.pg_dsn)")
        return store

    # ---- operations (sync) ---------------------------------------------------------------------------------------
    def call(self, name: str, *args, **kwargs):
        return self._run(getattr(self._store(), name)(*args, **kwargs))

    def reconcile(self) -> dict:
        s = self._store()
        return self._run(WorkGraphReconciler(s, PgSources(self._pool)).reconcile(), 600)

    def rebuild(self, *, force: bool = False) -> dict:
        s = self._store()
        return self._run(WorkGraphReconciler(s, PgSources(self._pool)).rebuild(force=force), 1800)

    def status(self) -> dict:
        out = self._run(self._store().status())
        out["worker"] = {"steps": self.worker.steps if self.worker else 0, "last_error": self.worker.last_error if self.worker else None}
        return out


# --------------------------------------------------------------------------- request handling
def _csv(value: str | None) -> list[str]:
    return [x for x in (value or "").split(",") if x]


def handle(service: WorkGraphService | None, principal: Mapping[str, Any] | None, method: str, parts: list[str],
           query: Mapping[str, str], body: Mapping[str, Any] | None = None, if_match: str | None = None
           ) -> tuple[int, dict, dict]:
    """``parts`` is the path after ``graph/work``.  Every miss, hidden or not, is the same 404."""
    if service is None:
        return 404, {"error": "not found"}, {}
    q = query.get
    try:
        s = service
        if method == "GET":
            if parts == ["entities"]:
                return 200, s.call("list_entities", principal, kinds=_csv(q("kind")), project_id=q("project_id") or None,
                                   status=q("status") or None, include_tombstoned=q("include_tombstoned") == "true",
                                   as_of=q("as_of") or None, limit=q("limit"), cursor=q("cursor")), {}
            if parts == ["entity"]:
                doc = s.call("get_entity", principal, q("ref") or "", as_of=q("as_of") or None)
                return 200, doc, {"ETag": doc["etag"]}
            if parts == ["search"]:
                return 200, s.call("search", principal, q("q") or "", kinds=_csv(q("kind")), project_id=q("project_id") or None,
                                   limit=q("limit"), cursor=q("cursor")), {}
            if parts == ["snapshot"]:
                return 200, s.call("snapshot", principal, q("root") or "", depth=q("depth") or 2, max_nodes=q("max_nodes") or 200,
                                   edge_types=_csv(q("edge_types")) or None, as_of=q("as_of") or None), {}
            if len(parts) == 2 and parts[0] in ("projects", "issues", "tasks"):
                kind = {"projects": "project", "issues": "issue", "tasks": "task"}[parts[0]]
                return 200, s.call("centric", principal, f"{kind}:{parts[1]}", depth=q("depth") or 2,
                                   max_nodes=q("max_nodes") or 400, as_of=q("as_of") or None), {}
            if parts == ["centric"]:
                return 200, s.call("centric", principal, q("ref") or "", depth=q("depth") or 2, max_nodes=q("max_nodes") or 400,
                                   as_of=q("as_of") or None), {}
            if parts == ["facts"]:
                return 200, s.call("facts", principal, q("ref") or "", fact_kind=q("kind") or None, as_of=q("as_of") or None,
                                   limit=q("limit")), {}
            if parts == ["layout"]:
                doc = s.call("get_layout", principal, q("ref") or "", which=q("which") or "effective")
                return 200, doc, {"ETag": doc["etag"]}
            if parts == ["teams"]:
                return 200, s.call("list_teams", principal, status=q("status") or None, limit=q("limit"), cursor=q("cursor")), {}
            if parts == ["status"]:
                if (principal or {}).get("kind") != "operator":
                    return 404, {"error": "not found"}, {}
                return 200, s.status(), {}
        elif method in ("PUT", "POST"):
            body = body or {}
            if parts == ["layout"]:
                doc = s.call("put_layout", principal, str(body.get("ref") or q("ref") or ""), body.get("document"),
                             shared=body.get("shared") is True, if_match=if_match or body.get("if_match"))
                return 200, doc, {"ETag": doc["etag"]}
            if parts == ["teams"] and method == "POST":
                return 200, s.call("team_command", principal, "create", body), {}
            if len(parts) == 3 and parts[0] == "teams" and parts[2] in ("rename", "archive") and method == "POST":
                return 200, s.call("team_command", principal, parts[2], body, parts[1]), {}
            if parts == ["reconcile"] and method == "POST":
                if (principal or {}).get("kind") != "operator":
                    return 404, {"error": "not found"}, {}
                return 200, s.reconcile(), {}
    except wc.NotFoundOrForbidden:
        return 404, {"error": "not found"}, {}
    except wc.PreconditionRequired:
        return 428, {"error": "If-Match required"}, {}
    except wc.PreconditionFailed:
        return 412, {"error": "stale etag; re-read the document"}, {}
    except SnapshotRequired as exc:
        return 409, {"error": str(exc), "snapshot_required": True}, {}
    except Unavailable as exc:
        return 503, {"error": f"work graph unavailable: {exc}"}, {}
    except (ValueError, KeyError, TypeError) as exc:                  # includes ContractError
        return 400, {"error": str(exc) if isinstance(exc, ValueError) else "bad request"}, {}
    except Exception:                                                 # noqa: BLE001 - never echo internals
        log.exception("work graph request failed")
        return 500, {"error": "internal error"}, {}
    return 404, {"error": "not found"}, {}


def encode(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body).encode()
