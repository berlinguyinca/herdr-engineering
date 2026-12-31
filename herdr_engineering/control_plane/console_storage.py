"""Serialize direct control-plane access and lease pooled connections for console operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import asyncpg

from .bridge import PostgresSource
from .projection_history import DurableHistoryUnavailable, PostgresHistory


def supports_console(source: object) -> bool:
    """Whether the durable history can serve console operations, directly or from a pool."""
    return isinstance(source, PostgresSource) or callable(getattr(source, "_get_pool", None))


def console_query[T](
    source: PostgresSource | PostgresHistory,
    operate: Callable[[asyncpg.Connection], Awaitable[T]],
) -> T:

    async def pooled():
        pool = await source._get_pool()
        async with pool.acquire(timeout=5) as conn:
            return await operate(conn)

    async def fallback():
        if source._conn is None or source._conn.is_closed():
            if not source._dsn:
                raise RuntimeError("console storage unavailable")
            source._conn = await asyncpg.connect(source._dsn, timeout=5)
        return await operate(source._conn)

    if isinstance(source, PostgresSource):
        with source._query_lock:
            # A closed source has stopped its loop: work submitted to it never finishes.
            if source._history_closed:
                raise DurableHistoryUnavailable("closed")
            return source._run(fallback())
    if getattr(source, "_closed", False):
        raise DurableHistoryUnavailable("closed")
    return source.run(pooled())
