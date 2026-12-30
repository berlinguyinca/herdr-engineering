"""Inspector durability across one private PostgreSQL transaction, including rollback."""

import asyncio
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.inspector_kinds import is_moved
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane._private_pg import private_postgres


@pytest.fixture
def database():
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("local PostgreSQL binaries required")
        with asyncio.Runner() as runner:
            run = runner.run
            conn = run(asyncpg.connect(dsn))
            try:
                run(
                    Migrator(conn).apply(
                        str(Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations")
                    )
                )
                yield DurableEventSink(conn=conn, run=run), conn, run
            finally:
                run(conn.close())


def test_journal_is_the_default_and_invalid_modes_cannot_fall_back():
    assert ControlPlaneRepo().inspector_write_mode == "journal"
    for mode in ("invalid", False, None, [], "dual", "tables"):
        with pytest.raises(ValueError):
            ControlPlaneRepo(inspector_write_mode=mode)


@pytest.mark.parametrize("mode", ["journal", "dual", "tables"])
def test_route_writes_and_redelivery(database, mode):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode=mode)
    usage = {
        "kind": "usage",
        "event_id": "usage-one",
        "input_tokens": 11,
        "output_tokens": 5,
        "model": "local",
    }
    assert repo.inspector.ingest("s1", usage)["accepted"]
    repo.inspector.ingest("s1", usage)
    repo.inspector.set_prefs({"max_events_per_session": 20}, session_id="s1")
    journal = run(conn.fetch("SELECT event_type FROM fabric_events ORDER BY event_type"))
    kinds = [r["event_type"] for r in journal]
    assert "inspector.preferences" in kinds
    assert kinds.count("inspector.usage") == int(mode != "tables" or not is_moved("usage"))
    detailed = int(mode != "journal")
    assert (
        run(conn.fetchval("SELECT count(*) FROM inspector_events WHERE event_kind='usage'"))
        == detailed
    )
    assert (
        run(conn.fetchval("SELECT coalesce(sum(input_tokens),0) FROM inspector_rollup"))
        == 11 * detailed
    )
    assert (
        run(conn.fetchval("SELECT count(*) FROM inspector_events WHERE event_kind='preferences'"))
        == 0
    )


@pytest.mark.parametrize("table", ["inspector_events", "inspector_rollup", "fabric_events"])
def test_required_write_rolls_back_every_destination(database, table):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="dual")
    run(conn.execute(f"ALTER TABLE {table} RENAME TO unavailable"))
    with pytest.raises(RuntimeError, match="persistence unavailable"):
        repo.inspector.ingest(
            "s1",
            {
                "kind": "message",
                "event_id": "m1",
                "role": "assistant",
                "text": "stored only after commit",
            },
        )
    run(conn.execute(f"ALTER TABLE unavailable RENAME TO {table}"))
    for name in ["fabric_events", "inspector_events", "inspector_rollup", "rollup_seen"]:
        assert run(conn.fetchval(f"SELECT count(*) FROM {name}")) == 0
    assert repo.inspector.ingest(
        "s1", {"kind": "message", "event_id": "m1", "role": "assistant", "text": "retry"}
    )["accepted"]
    for name in ["fabric_events", "inspector_events", "inspector_rollup", "rollup_seen"]:
        assert run(conn.fetchval(f"SELECT count(*) FROM {name}")) == 1


def test_best_effort_respects_cooldown_and_required_retries_immediately(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink, inspector_write_mode="dual")
    run(conn.execute("ALTER TABLE inspector_events RENAME TO unavailable"))
    for n in range(2):
        assert repo.inspector.ingest("s", {"kind": "model", "model": f"local-{n}"})["accepted"]
    assert sink.write_health()["failed_writes"] == 1
    assert sink.write_health()["dropped_events"] == 2
    run(conn.execute("ALTER TABLE unavailable RENAME TO inspector_events"))
    assert repo.inspector.ingest("s", {"kind": "usage", "input_tokens": 7})["accepted"]
    assert not sink.write_health()["degraded"]
    assert run(conn.fetchval("SELECT sum(input_tokens) FROM inspector_rollup")) == 7


def test_duplicate_detail_does_not_add_a_row_in_another_partition(database):
    from herdr_engineering.control_plane.inspector_store_sql import insert_inspector_event

    _, conn, run = database
    row = {
        "entity_type": "inspector",
        "entity_id": "s1",
        "event_id": "unique",
        "event_type": "inspector.usage",
        "sequence": 1,
        "source_timestamp": "2026-01-01T00:00:00Z",
        "ingest_timestamp": "2026-01-01T00:00:00Z",
        "payload": {"kind": "usage", "input_tokens": 11},
    }
    assert run(insert_inspector_event(conn, row))
    assert not run(
        insert_inspector_event(conn, {**row, "ingest_timestamp": "2026-01-02T00:00:00Z"})
    )
    assert run(conn.fetchval("SELECT count(*) FROM inspector_events")) == 1
    assert run(conn.fetchval("SELECT sum(input_tokens) FROM inspector_rollup")) == 11


@pytest.mark.parametrize("mode", ["dual", "tables", "journal", "unknown", True, None])
def test_fleet_validates_inspector_write_mode(tmp_path, mode):
    import yaml

    from herdr_engineering.cli import _inspector_write_mode
    from herdr_engineering.fleet_config import FleetConfigError, load_fleet_config

    path = tmp_path / "fleet.yaml"
    section = {"inspector_write_mode": mode}
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "sections": {"control_plane": {"roles": ["control-plane"], "values": section}},
                "hosts": {},
            }
        )
    )
    path.chmod(0o600)
    if mode not in ("dual", "tables", "journal"):
        with pytest.raises(FleetConfigError, match="inspector_write_mode"):
            load_fleet_config(path)
        with pytest.raises(SystemExit):
            _inspector_write_mode(section, collab_only=False, dsn="configured")
        return
    cp = load_fleet_config(path).section("control_plane")
    assert _inspector_write_mode(cp, collab_only=False, dsn="configured") == mode
    assert _inspector_write_mode(cp, collab_only=True, dsn=None) == "journal"
    if mode != "journal":
        with pytest.raises(SystemExit):
            _inspector_write_mode(cp, collab_only=False, dsn=None)
