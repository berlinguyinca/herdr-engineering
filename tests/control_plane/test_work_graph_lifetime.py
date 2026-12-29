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
