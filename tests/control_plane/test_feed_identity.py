"""Native workspace and session identity through actual feed events."""
import json
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.control_plane import bridge
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def make_svc(repo=None):
    return IngestService(repo or ControlPlaneRepo())


@pytest.mark.parametrize("source", ["a:b",123])
def test_invalid_session_source_rejected(source):
    repo=ControlPlaneRepo()
    with pytest.raises(ValueError,match="invalid source"):
        make_svc(repo).ingest({"entity_type":"session","entity_id":"s","event_type":"session.started","source":source})
    assert not repo.list_sessions()


@pytest.mark.parametrize("events", [
    ["workspace.created", "pane.agent_detected", "workspace.focused"],
    ["pane.agent_detected", "workspace.focused"],
])
def test_feed_plugin_workspace_events_ingest_and_replay(events):
    """Exercise the real JS producer and Python ingest/repository boundary."""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", """
import { readFileSync } from 'node:fs';
import { mapEvent } from './deploy/herdr-cp-feed-plugin/emit.js';
const events = JSON.parse(readFileSync(0, 'utf8'));
console.log(JSON.stringify(events.map(event => mapEvent({
  HERDR_PLUGIN_EVENT: event, HERDR_WORKSPACE_ID: 'wK',
  HERDR_PANE_ID: 'wK:p1', HERDR_SESSION_NAME: 'eng',
}, { host: 'feed-host', info: { wK: {
  title: event === 'workspace.focused' ? 'Focused workspace' : 'Created workspace',
  cwd: '/work/project',
} } }))));
"""], input=json.dumps(events), text=True, capture_output=True, check=True,
        cwd=Path(__file__).resolve().parents[2], timeout=10,
    )
    repo = ControlPlaneRepo()
    svc = make_svc(repo)
    session_id = "herdr:feed-host:eng:wK%3Ap1"
    for event, envelopes in zip(events, json.loads(result.stdout), strict=True):
        for envelope in envelopes:
            svc.ingest(envelope)

    def assert_workspace(sessions):
        assert set(sessions)=={session_id}
        session = sessions[session_id]
        assert session["workspace_id"] == "wK"
        assert session["workspace_name"] == "Created workspace"

    state = repo.export_state()
    assert_workspace(state["sessions"])
    _, sessions, *_ = bridge._reconstruct_from_events(state["events"])
    assert_workspace(sessions)


def test_workspace_move_clears_unreported_name_on_replay():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", workspace_id="w1", workspace_name="Original")
    repo.upsert_session("s", workspace_id="w2")
    state = repo.export_state()
    _, sessions, *_ = bridge._reconstruct_from_events(state["events"])
    for row in (sessions["s"], repo.get_session("s")):
        assert row["workspace_id"] == "w2"
        assert not row.get("workspace_name")
