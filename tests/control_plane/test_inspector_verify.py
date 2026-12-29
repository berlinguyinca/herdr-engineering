"""Verify the cutover against a private, migrated PostgreSQL journal and archive."""

from herdr_engineering.control_plane.inspector_backfill import BackfillConfig, run, run_batch
from herdr_engineering.control_plane.inspector_verify import verify
from tests.control_plane.test_inspector_backfill import connection as private_db
from tests.control_plane.test_inspector_backfill import seed

connection = private_db


def test_verification_refuses_missing_or_partial_backfill(connection):
    conn, call = connection
    call(seed(conn))
    assert not call(verify(conn, 5, 7)).ok
    partial = call(run_batch(conn, BackfillConfig(enabled=True, dry_run=False, batch_size=1)))
    assert partial.applied == 1 and not partial.complete
    assert not call(verify(conn, 5, 7)).ok
    assert call(conn.fetchval("SELECT count(*) FROM verification_record WHERE ok")) == 0


def test_compares_all_totals_and_sampled_history(connection):
    conn, call = connection
    call(seed(conn))
    call(conn.execute("""UPDATE fabric_events_archive SET entity_id='s2' WHERE event_id='c'"""))
    call(run(conn, BackfillConfig(enabled=True, dry_run=False)))
    passed = call(verify(conn, 1, 42))
    assert passed.ok and len(passed.sample) == 1
    assert call(conn.fetchval("SELECT count(*) FROM verification_record WHERE ok")) == 1
    assert passed.sample == call(verify(conn, 1, 42)).sample
    call(
        conn.execute(
            "UPDATE inspector_rollup SET input_tokens=input_tokens+1 WHERE session_id='s2'"
        )
    )
    assert not call(verify(conn, 1, 42)).ok
    call(
        conn.execute(
            "UPDATE inspector_rollup SET input_tokens=input_tokens-1 WHERE session_id='s2'"
        )
    )
    call(conn.execute("DELETE FROM inspector_events WHERE session_id='s1'"))
    report = call(verify(conn, 5, 42))
    assert not report.ok and report.counts["missing_detail"] > 0
    assert not call(conn.fetchval("SELECT ok FROM verification_record ORDER BY id DESC LIMIT 1"))
    assert call(conn.fetchval("SELECT count(*) FROM fabric_events")) == 5
