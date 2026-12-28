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
