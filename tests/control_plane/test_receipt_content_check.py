"""A retry that reaches the journal is checked against the stored content, not only its source position."""

import pytest

from herdr_engineering.control_plane.envelope import EnvelopeConflict
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_envelope_v2 import PRINCIPAL, body
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


@pytest.mark.parametrize("kind", ["task", "session"])
def test_the_same_content_after_a_lost_acknowledgement_is_a_duplicate(database, kind):
    sink, conn, run = database
    event = body(entity_type=kind, payload={})
    IngestService(ControlPlaneRepo(sink=sink)).ingest(event, PRINCIPAL)
    assert IngestService(ControlPlaneRepo(sink=sink)).ingest(event, PRINCIPAL)["envelope"]["duplicate"] is True
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE event_id='ev-0'")) == 1


@pytest.mark.parametrize("kind", ["task", "session"])
def test_other_content_under_a_stored_event_id_is_a_conflict(database, kind):
    sink, conn, run = database
    IngestService(ControlPlaneRepo(sink=sink)).ingest(body(entity_type=kind, payload={}), PRINCIPAL)
    repo = ControlPlaneRepo(sink=sink)
    with pytest.raises(EnvelopeConflict):
        IngestService(repo).ingest(body(entity_type=kind, payload={"title": "other"}), PRINCIPAL)
    assert run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE event_id='ev-0'")) == 1
    assert repo.ledger.source_states() == []


@pytest.mark.parametrize("kind", ["task", "session"])
def test_a_row_stored_before_digests_existed_is_acknowledged_by_identity(database, kind):
    sink, conn, run = database
    event = body(entity_type=kind, payload={})
    IngestService(ControlPlaneRepo(sink=sink)).ingest(event, PRINCIPAL)
    run(conn.execute("UPDATE fabric_events SET payload='{}'"))
    assert IngestService(ControlPlaneRepo(sink=sink)).ingest(event, PRINCIPAL)["envelope"]["duplicate"] is True
