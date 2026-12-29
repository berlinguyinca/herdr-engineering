"""CI report summaries retain one row per run while history remains pageable."""

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.projection_checkpoint import COMPACT_TYPES
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


def test_ci_reports_and_tied_arrivals_survive_compaction(database):
    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    reference = ControlPlaneRepo(now=lambda: 1_800_000_000, sink=sink)
    for number in (1, 2, 3, 1):
        reference.observe_ci_pipeline(
            {
                "repository": "r",
                "run_number": number,
                "status": "success"
                if reference._events.get(("ci_observation", "r:1"))
                else "pending",
            }
        )
    for publish in (True, False):
        live = ControlPlaneRepo(now=lambda: 1_800_000_000, sink=sink)
        source = PostgresSource(dsn=dsn, checkpoint_publish=publish)
        try:
            load_into(live, source)
            assert live.ci_reports() == reference.ci_reports()
            assert len(live._events[("ci_observation", "r:1")]) == 1
            assert len(live.stream("ci_observation", "r:1")) == 2
            assert live.stream_page("ci_observation", "r:1", limit=1)["has_more"]
            if not publish:
                assert source.recovery_info["mode"] == "checkpoint"
        finally:
            source.close()
    assert {"ci_report", "ci_observation", "ci_telemetry", "ci_logtests"} <= COMPACT_TYPES


def test_direct_ci_updates_bound_arrival_order_and_keep_sql_history(database):
    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(dsn=f"postgresql://t@/postgres?host={socket}")
    repo = ControlPlaneRepo(sink=sink)
    try:
        load_into(repo, source)
        for kind in ("ci_report", "ci_observation", "ci_logtests", "ci_telemetry"):
            for i in range(6):
                repo.record_event(kind, "example", "update", {"rev": i}, require_durable=True)
            assert len(repo._events[(kind, "example")]) == 1
            assert len([ref for ref in repo._event_order if ref[0] == kind]) == 1
            assert [e["payload"]["rev"] for e in repo.stream(kind, "example")] == list(range(6))
            assert [e["payload"]["rev"] for e in repo.events_of_type(kind)] == list(range(6))
    finally:
        source.close()
