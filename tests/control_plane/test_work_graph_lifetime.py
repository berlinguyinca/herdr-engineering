"""A closed graph must return the event loop descriptors on each service restart."""

import threading

import pytest

from herdr_engineering.control_plane.work_graph_service import Unavailable, WorkGraphService
from tests.control_plane.wg_pg import wg_pg as private_pg

wg_pg = private_pg


def graph_threads():
    return {t for t in threading.enumerate() if t.name.startswith("herdr-work-graph-")}


def test_lazy_graph_releases_its_thread_and_selector_on_every_close(wg_pg):
    before = graph_threads()
    for _ in range(12):
        graph = WorkGraphService(wg_pg["dsn"], autostart=False)
        try:
            assert graph.status()["counts"]["events"] == 0
            loop = graph._loop
        finally:
            graph.close()
        graph.close()
        assert loop.is_closed()
        assert graph_threads() == before
        assert not graph.available()
        with pytest.raises(Unavailable):
            graph.status()


def test_background_graph_can_close_during_or_after_connect(wg_pg):
    before = graph_threads()
    for wait in [False, True] * 5:
        graph = WorkGraphService(wg_pg["dsn"])
        try:
            if wait:
                assert graph.status()["counts"]["events"] == 0
        finally:
            graph.close()
        assert graph_threads() == before
        assert not graph.available()


def test_close_does_not_start_an_unused_service(wg_pg):
    graph = WorkGraphService(wg_pg["dsn"], autostart=False)
    graph.close()
    with pytest.raises(Unavailable):
        graph.status()
    assert graph._loop is None


def test_closing_an_inflight_query_returns_unavailable_and_drains_connection(wg_pg):
    from concurrent.futures import ThreadPoolExecutor

    graph = WorkGraphService(wg_pg["dsn"], autostart=False)
    graph.status()
    started = threading.Event()

    async def query():
        async with graph._pool.acquire() as conn:
            started.set()
            await conn.execute("SELECT pg_sleep(30)")

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(graph._run, query())
        try:
            assert started.wait(3)
        finally:
            graph.close()
        with pytest.raises(Unavailable):
            future.result(3)
    assert graph._loop.is_closed() and graph._pool is None


def test_reject_unmigrated_database_without_retaining_a_pool():
    from tests.control_plane._private_pg import private_postgres

    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("requires local PostgreSQL tools")
        graph = WorkGraphService(dsn, autostart=False)
        try:
            with pytest.raises(Unavailable, match="not migrated"):
                graph.status()
            assert graph._pool is None
        finally:
            graph.close()


def test_no_dsn_reports_the_missing_setting():
    graph = WorkGraphService(None)
    with pytest.raises(Unavailable, match="no database configured"):
        graph.status()
