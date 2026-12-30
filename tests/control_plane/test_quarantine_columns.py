"""Check the entire archived row on a disposable PostgreSQL database."""

import json

import pytest

from herdr_engineering.control_plane.collab_repair import SchemaTooOldError, repair_postgres
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


@pytest.mark.parametrize("compatible", [True, False])
def test_quarantine_preserves_all_columns_or_rolls_back(database, compatible):
    _, conn, run = database
    run(conn.execute("""
        ALTER TABLE fabric_events ADD COLUMN "extra context" jsonb;
        CREATE TABLE fabric_events_quarantine (LIKE fabric_events);
        ALTER TABLE fabric_events_quarantine DROP COLUMN payload;
        ALTER TABLE fabric_events_quarantine ADD COLUMN payload jsonb;
        INSERT INTO fabric_events
          (event_id,sequence,entity_type,entity_id,event_type,source_timestamp,payload,"extra context")
          VALUES ('sample',1,'collab','foreign','member_added',now(),'{"user":"test"}','{"tag":"keep"}')
    """))
    read = "SELECT to_jsonb(e) FROM fabric_events e"
    original = json.loads(run(conn.fetchval(read)))
    if not compatible:
        run(conn.execute('ALTER TABLE fabric_events_quarantine DROP COLUMN "extra context"'))
        with pytest.raises(SchemaTooOldError):
            run(repair_postgres(conn, apply=True, confirmed=True))
        assert json.loads(run(conn.fetchval(read))) == original
        assert run(conn.fetchval("SELECT count(*) FROM fabric_events_quarantine")) == 0
        return

    report = run(repair_postgres(conn, apply=True, confirmed=True))
    assert len(report["quarantine"]) == 1
    archived = run(conn.fetchval(
        "SELECT to_jsonb(q) - 'quarantine_reason' - 'quarantined_at' FROM fabric_events_quarantine q"
    ))
    assert json.loads(archived) == original
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events")) == 0
