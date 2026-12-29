"""The live reader needs only one row per host after replay has restored telemetry."""

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.projection_checkpoint import COMPACT_TYPES, FOLDABLE_TYPES
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_capsule_bound_streams import NOW, observation, observed_state
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


def test_bounded_live_stream_retains_history_and_telemetry(database):
    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    expected = ControlPlaneRepo(now=lambda: NOW, sink=sink)
    for n in range(15):
        expected.save_scheduler_observation("h1", observation("h1", n))
    reference = observed_state(expected, "h1")
    for publish in (True, False):
        live = ControlPlaneRepo(now=lambda: NOW, sink=sink)
        source = PostgresSource(dsn=dsn, checkpoint_publish=publish)
        key = ("scheduler_observation", "h1")
        try:
            load_into(live, source)
            assert observed_state(live, "h1") == reference
            assert live._durable_history is not None
            assert len(live._events[key]) == 1
            assert len(live.stream(*key)) == 15
            page = live.stream_page(*key, limit=3)
            assert [e["sequence"] for e in page["events"]] == [12, 13, 14]
            if not publish:
                assert source.recovery_info["mode"] == "checkpoint"
                live.save_scheduler_observation("h1", observation("h1", 15))
                assert len(live._events[key]) == 1
                assert len(live.stream(*key)) == 16
                assert live.scheduler_observation("h1")["sample"]["sequence"] == 15
                with live.scheduler_admission():
                    for n in range(16, 20):
                        live.save_scheduler_observation("h1", observation("h1", n))
                assert len(live._events[key]) == 1
                assert live._events[key][0]["sequence"] == 19
                assert not any(e[0] == key[0] for e in live._event_order)
                assert len(live.stream(*key)) == 20
                reference = observed_state(live, "h1")
        finally:
            source.close()
    source = PostgresSource(dsn=dsn, require_checkpoint=True)
    try:
        restored = ControlPlaneRepo(now=lambda: NOW)
        load_into(restored, source)
        assert observed_state(restored, "h1") == reference
        assert len(restored._events[key]) == 1
        assert len(restored.stream(*key)) == 20
    finally:
        source.close()
    assert "scheduler_observation" in COMPACT_TYPES
    assert {"token_usage", "resource_usage"} <= FOLDABLE_TYPES


def test_legacy_replay_keeps_window_when_no_sql_history_provider_exists(database):
    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(dsn=f"postgresql://t@/postgres?host={socket}", use_checkpoints=False)
    live = ControlPlaneRepo(now=lambda: NOW, sink=sink)
    try:
        load_into(live, source)
        for n in range(5):
            live.save_scheduler_observation("h1", observation("h1", n))
        page = live.stream_page("scheduler_observation", "h1", limit=4)
        assert page["has_more"]
        assert len(live.stream("scheduler_observation", "h1")) == 5
    finally:
        source.close()
