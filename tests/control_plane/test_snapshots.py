"""Session snapshots and ordered replay on isolated PostgreSQL."""

from herdr_engineering.control_plane import events, snapshots, worker
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def test_snapshot_save_load_latest(database):
    _, conn, run = database
    store = snapshots.SnapshotStore(conn)
    run(store.save("session", "s1", {"progress": 0.9}, 20))
    run(store.save("session", "s1", {"progress": 0.5}, 10))
    assert run(store.load_latest("session", "s1")) == ({"progress": 0.9}, 20)


def test_recover_folds_later_events(database):
    _, conn, run = database
    store = snapshots.SnapshotStore(conn)
    journal = events.EventStore(conn)
    for i, data in enumerate(
        [{"host": "first"}, {"progress": 0.6}, {"status": "review"}, {"progress": 0.7}]
    ):
        run(
            journal.append(
                events.Event(
                    event_id=f"row{i}",
                    entity_type="session",
                    entity_id="s1",
                    sequence=i,
                    event_type="SessionUpdated",
                    payload=data,
                )
            )
        )
    assert run(snapshots.recover("session", "s1", store, journal))["host"] == "first"
    run(store.save("session", "s1", {"host": "changed", "status": "running", "progress": 0.5}, 0))
    assert run(snapshots.recover("session", "s1", store, journal)) == {
        "host": "changed",
        "status": "review",
        "progress": 0.7,
    }


def test_worker_omits_unused_snapshot_stage(database):
    _, conn, run = database
    result = run(worker.run_one_pass(conn))
    assert "snapshots" not in result
    assert run(conn.fetchval("SELECT count(*) FROM state_snapshots")) == 0
