"""Old receipt digests cannot authorize retries, even after a cold ledger start."""

import pytest

from herdr_engineering.control_plane.envelope import EnvelopeConflict, normalize_envelope
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_envelope_v2 import PRINCIPAL, _post, body
from tests.control_plane.test_envelope_v2 import http as loopback
from tests.control_plane.test_inspector_write_modes import database as private_database

http = loopback
database = private_database

# Pinned v2 receipts for body(0, entity_type=kind, payload={}) before the scope change.
PREVIOUS = {
    "task": "59f4bcfdc134f89ce6483666afa7b8eba99590c316f94682c3b81d9810290df8",
    "session": "bb844fcc17857dc34916216776868d8f4229f5b6431e6359693bc4b17cf1fd04",
}


@pytest.mark.parametrize("digest", [None, PREVIOUS["task"]])
def test_http_old_receipt_is_a_conflict_not_a_duplicate(http, digest):
    base, repo = http
    _, ack = _post(base, body(1, event_id="other"))
    assert ack["entity"]["envelope"]["duplicate"] is False
    actor = repo.stream("task", "t1")[0]["actor"]
    event = body(payload={})
    env = normalize_envelope(event, actor, "2026-12-01T00:00:00Z")
    assert "mission_id" not in env
    repo.ledger.commit({**env, "content_hash": digest})
    before = repo.export_state()
    assert _post(base, event)[0] == 409
    assert repo.export_state() == before


@pytest.mark.parametrize("kind", ["task", "session"])
@pytest.mark.parametrize("missing", [False, True])
def test_cold_retry_checks_stored_content_before_reapplying(database, kind, missing):
    sink, conn, run = database
    event = body(entity_type=kind, payload={})
    IngestService(ControlPlaneRepo(sink=sink)).ingest(event, PRINCIPAL)
    fresh = IngestService(ControlPlaneRepo(sink=sink))
    assert fresh.ingest(event, PRINCIPAL)["envelope"]["duplicate"]
    if missing:
        run(conn.execute("UPDATE fabric_events SET payload='{}' WHERE event_id='ev-0'"))
    else:
        run(
            conn.execute(
                """UPDATE fabric_events SET payload=jsonb_set(
            payload,'{_envelope,content_sha256}',to_jsonb($1::text)) WHERE event_id='ev-0'""",
                PREVIOUS[kind],
            )
        )
    count = run(conn.fetchval("SELECT count(*) FROM fabric_events"))
    repo = ControlPlaneRepo(sink=sink)
    with pytest.raises(EnvelopeConflict):
        IngestService(repo).ingest(event, PRINCIPAL)
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events")) == count
    assert repo.ledger.source_states() == [] and not repo.list_sessions()
