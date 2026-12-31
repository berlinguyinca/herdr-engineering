"""Session identity stays independent across workspaces and source feeds."""
import pytest

from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo


@pytest.mark.parametrize("source", ["herdr", "pi", "PI "])
def test_workspace_updates_do_not_replace_a_different_session(source):
    repo = ControlPlaneRepo()
    service = IngestService(repo)
    for sid in ("one","two"):
        service.ingest({"entity_type":"session","entity_id":sid,"event_type":"session.started",
                        "source":source,"payload":{"workspace_id":"w1","workspace_name":"shared"}})
    service.ingest({"entity_type":"session","entity_id":"two","event_type":"session.updated",
                    "source":source,"payload":{"workspace_id":"w2"}})
    assert repo.get_session("one")["workspace_name"]=="shared"
    assert repo.get_session("two")["workspace_name"] is None
    assert repo.get_session("two")["workspace_id"]=="w2"
