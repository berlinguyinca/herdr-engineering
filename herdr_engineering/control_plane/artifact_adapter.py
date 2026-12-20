"""Synchronous HTTP boundary for an async durable ArtifactStore.

The control-plane HTTP server is stdlib/threaded. This adapter owns the async
store and its event loop on one dedicated thread, so asyncpg connections and
RustFS clients are never moved between request loops.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable

# Serialize ACL changes with authorization checks. Blob operations remain ordered
# together, including digest locks that prevent an upload racing a purge.
_METADATA = frozenset(
    {
        "report_permission",
        "record_acl_event",
        "load_acl",
        "operator_member_access",
        "lifecycle_of",
        "tombstoned_ids",
        "get_record",
        "list_records",
        "get",
        "get_version",
        "list_versions",
        "list_version_summaries",
        "list_lifecycle_events",
    }
)


# Expire only transfer requests with no prior in-memory side effects. Persistence
# callbacks (for example ACL revocation) must always reach the database.
_TRANSFER_REQUESTS = frozenset(
    {
        "version_text_diff",
        "download",
        "register",
        "complete_upload",
        "put_upload_part",
        "commit_version",
    }
)


_LIFECYCLE = frozenset(
    {
        "archive_artifact",
        "restore_artifact",
        "tombstone_artifact",
        "delete_many",
        "restore_many",
        "record_retraction",
        "purge_now",
        "purge_due",
    }
)


class SyncArtifactAdapter:
    def __init__(
        self,
        store_factory: Callable[[], object],
        *,
        independent_metadata: bool = False,
        _metadata_only: bool = False,
        queue_timeout: float = 30.0,
    ):
        self._queue_timeout = queue_timeout
        self._metadata = None
        self._metadata_only = _metadata_only
        self._owned = independent_metadata or _metadata_only
        self._guard = threading.Lock()
        self._lifecycle_done = threading.Condition()
        self._lifecycle_pending = 0
        self._ready = threading.Event()
        self._closed = False
        self._error: BaseException | None = None
        self._store = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._bootstrap, args=(store_factory,), daemon=True, name="herdr-artifact-store"
        )
        self._thread.start()
        self._ready.wait()
        if self._error is not None:
            raise RuntimeError("artifact store adapter failed to start") from self._error

        if independent_metadata:
            try:
                self._metadata = SyncArtifactAdapter(store_factory, _metadata_only=True)
            except BaseException:
                self.close()
                raise

    def _bootstrap(self, store_factory):
        asyncio.set_event_loop(self._loop)
        try:

            async def create():
                self._operation_lock = asyncio.Lock()
                result = store_factory()
                return await result if hasattr(result, "__await__") else result

            self._store = self._loop.run_until_complete(create())
        except BaseException as exc:  # surfaced by constructor
            self._error = exc
        finally:
            self._ready.set()
        if self._error is None:
            self._loop.run_forever()
        self._loop.close()

    def __call__(self, method: str, *args, **kwargs):
        if self._closed:
            raise RuntimeError("artifact store adapter is closed")
        if not method or method.startswith("_"):
            raise ValueError("invalid artifact store method")
        if self._metadata is not None and method in _METADATA:
            if method != "record_acl_event":
                with self._lifecycle_done:
                    if not self._lifecycle_done.wait_for(
                        lambda: not self._lifecycle_pending, timeout=15
                    ):
                        raise TimeoutError("artifact lifecycle update still pending")
            return self._metadata(method, *args, **kwargs)
        if self._metadata is not None and method in _LIFECYCLE:
            with self._lifecycle_done:
                self._lifecycle_pending += 1
            try:
                return self._invoke(method, *args, **kwargs)
            finally:
                with self._lifecycle_done:
                    self._lifecycle_pending -= 1
                    self._lifecycle_done.notify_all()
        return self._invoke(method, *args, **kwargs)

    def _invoke(self, method, *args, **kwargs):
        function = getattr(self._store, method, None)
        if function is None or not callable(function):
            raise AttributeError(f"artifact store method is unavailable: {method}")
        started = threading.Event()
        expired = threading.Event()

        async def serialized():
            # ArtifactStore owns one asyncpg connection; concurrent queries on
            # that connection are rejected even when they share an event loop.
            async with self._operation_lock:
                # Claim the operation atomically with respect to a caller timing out.
                with self._guard:
                    if expired.is_set():
                        raise TimeoutError("artifact operation expired in queue")
                    started.set()
                return await function(*args, **kwargs)

        with self._guard:
            if self._closed:
                raise RuntimeError("artifact store adapter is closed")
            future = asyncio.run_coroutine_threadsafe(serialized(), self._loop)
        if self._metadata_only and method != "record_acl_event":
            try:
                return future.result(timeout=15)
            except TimeoutError:
                future.cancel()
                raise
        if (
            self._owned
            and method in _TRANSFER_REQUESTS
            and not started.wait(timeout=self._queue_timeout)
        ):
            with self._guard:
                if not started.is_set():
                    expired.set()
                    future.cancel()
                    raise TimeoutError("artifact operation expired in queue")
        # Once admitted, mutations must reach their caller: lifecycle changes
        # require the HTTP handler to revoke shares and invalidate caches.
        return future.result()

    async def _drain(self):
        async with self._operation_lock:
            if self._owned:
                await self._store.close()

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            drain = asyncio.run_coroutine_threadsafe(self._drain(), self._loop)
            drain.add_done_callback(lambda _: self._loop.call_soon_threadsafe(self._loop.stop))
        if self._metadata is not None:
            self._metadata.close()
        self._thread.join(timeout=5)
        if drain.done():
            drain.result()
