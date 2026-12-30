"""Check retention decisions against a durable inspector journal (#1045)."""

import asyncio
import json
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.inspector import DURABLE_KINDS
from herdr_engineering.control_plane.inspector_kinds import is_moved
from tests.control_plane._private_pg import private_postgres
from tests.control_plane.test_inspector_snapshot import canon, store, stream


async def journal(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        rows = stream(n=300, seed=101)
        await conn.executemany(
            """
            INSERT INTO fabric_events(event_id, sequence, entity_type, entity_id, event_type,
                                      payload, source_timestamp, ingest_timestamp)
            VALUES ($1, $2, 'inspector', $3, $4, $5, $6::text::timestamptz, $7::text::timestamptz)
            """,
            [
                (
                    str(e["sequence"]),
                    e["sequence"],
                    e["entity_id"],
                    e["event_type"],
                    json.dumps(e["payload"]),
                    e["source_timestamp"],
                    e["ingest_timestamp"],
                )
                for e in rows
            ],
        )
        saved = await conn.fetch(
            "SELECT * FROM fabric_events WHERE entity_type='inspector' ORDER BY sequence"
        )
        return [{**row, "payload": json.loads(row["payload"])} for row in saved]
    finally:
        await conn.close()


def projected(events):
    inspector = store()
    inspector.hydrate(events)
    state = inspector.export_state()
    # Compare rendered state rather than the number of source rows consumed.
    for key in ("count", "watermark", "key"):
        state.pop(key)
    return canon(state)


def test_replay_parity_without_moved_kinds():
    migration = (
        Path(__file__).resolve().parents[2]
        / "deploy/control-plane/migrations/0001_control_plane.sql"
    )
    with private_postgres(migration) as dsn:
        if not dsn:
            pytest.skip("needs private PostgreSQL")
        events = asyncio.run(journal(dsn))
    assert {e["payload"]["kind"] for e in events if "kind" in e["payload"]} == DURABLE_KINDS
    retained = [e for e in events if not is_moved(e["payload"].get("kind", ""))]
    expected = projected(events)
    assert projected(retained) == expected
    # Removing a reducer input must be observable, even while no kinds have moved yet.
    without_usage = projected([e for e in events if e["event_type"] != "inspector.usage"])

    def totals(state):
        return sum(row["usage_totals"]["input_tokens"] for row in json.loads(state)["sessions"])

    assert totals(expected) > 0
    assert totals(without_usage) == 0
    assert expected != without_usage
