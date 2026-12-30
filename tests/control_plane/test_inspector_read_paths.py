"""The dashboard's inspector history API must page across both stores without duplicates."""

import json

from herdr_engineering.control_plane.bridge import PostgresSource
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as database_fixture

database = database_fixture


def test_mixed_pages_match_journal_and_read_past_gaps(database):
    sink, conn, run = database
    writer = ControlPlaneRepo(sink=sink, inspector_write_mode="dual")
    for index in range(5):
        assert writer.inspector.ingest(
            "s1",
            {
                "kind": "message",
                "event_id": str(index),
                "role": "assistant",
                "text": f"message {index}",
            },
        )["accepted"]

    def history(mode):
        repo = ControlPlaneRepo(sink=sink, inspector_write_mode=mode)
        repo._durable_history = PostgresSource(conn=conn, run=run)
        pages = []
        before = None
        for _ in range(4):
            page = repo.inspector_history_page("s1", limit=2, before=before)
            pages.append(page)
            if not page["has_more"]:
                break
            before = page["next_cursor"]
        return pages

    all_rows = history("journal")
    assert [len(p["events"]) for p in all_rows] == [2, 2, 1]
    assert history("dual") == history("tables") == all_rows
    # The three sources overlap. One row is only in the archive, one only
    # in the journal, one only in detail and two are duplicated across sources.
    run(
        conn.execute("""INSERT INTO fabric_events_archive(event_id,sequence,event_type,entity_type,entity_id,session_id,payload,source_timestamp,ingest_timestamp)
        SELECT event_id,sequence,event_type,entity_type,entity_id,session_id,payload,source_timestamp,ingest_timestamp FROM fabric_events
        WHERE payload->>'text' IN ('message 0','message 3')""")
    )
    run(
        conn.execute(
            "DELETE FROM inspector_events WHERE payload->>'text' IN ('message 0','message 1')"
        )
    )
    run(
        conn.execute(
            "DELETE FROM fabric_events WHERE payload->>'text' IN ('message 0','message 2')"
        )
    )
    for mode in ("dual", "tables"):
        assert json.dumps(history(mode), sort_keys=True) == json.dumps(all_rows, sort_keys=True)
    run(conn.execute("ALTER TABLE inspector_events RENAME TO unavailable"))
    assert sum(len(p["events"]) for p in history("journal")) == 4
