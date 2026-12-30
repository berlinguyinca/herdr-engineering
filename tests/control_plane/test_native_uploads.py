"""Public upload contract and server-derived binding records."""

import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.artifacts import ArtifactStore
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def test_session_binding_keeps_observed_identity_without_fabricating_hosts(database):
    _, conn, run = database
    store = ArtifactStore(conn, None)
    session = {
        "session_id": "session_seen",
        "host_id": "event_only_host",
        "status": "idle",
        "created_at": 1767225600.0,
        "updated_at": "2026-01-01T00:00:01+00:00",
        "workspace_id": "w1",
        "summary": "never copy this",
        "cmdline": "private invocation",
        "obsolete_binding": "private",
    }
    run(store.ensure_binding_context(session=session))
    run(store.ensure_binding_context(session={**session, "status": "working"}))
    row = run(conn.fetchrow("SELECT * FROM sessions WHERE session_id=$1", "session_seen"))
    assert row["status"] == "idle"
    assert row["host_id"] is None
    assert row["last_activity"].timestamp() == 1767225601
    data = json.loads(row["payload"])
    assert data["host_id"] == "event_only_host" and data["workspace_id"] == "w1"
    assert not {"cmdline", "summary", "obsolete_binding"}.intersection(data)


def test_binding_parameters_are_explicit_and_do_not_recreate_retired_parents():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", status="working")
    server = ControlPlaneServer(repo, port=0, api_keys={"writer": "operator"})
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()

    def upload(query):
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/artifacts?filename=log.txt&{query}",
            headers={"X-API-Key": "writer", "Content-Type": "text/plain"},
            data=b"hello",
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    try:
        for query in ("mission_id=retired", "session_id=s&session_id=b", "unrecognized=target"):
            with pytest.raises(HTTPError) as error:
                upload(query)
            assert error.value.code == 400
        with pytest.raises(HTTPError) as missing:
            upload("session_id=missing")
        assert missing.value.code == 404
        assert not repo.list_artifacts()
        record = upload("session_id=s")
        assert record["session_id"] == "s"
        assert "mission_id" not in record
    finally:
        server.shutdown()
        thread.join(timeout=4)


def test_retired_binding_is_absent_from_version_reads(database):
    _, conn, run = database
    store = ArtifactStore(conn, None)
    run(store.ensure_binding_context(session={"session_id": "s", "status": "active"}))
    artifact = run(store.register_logical(original_filename="log", created_by="owner"))
    aid = artifact["artifact_id"]
    row = run(
        store.commit_version(
            aid,
            base_version_id=None,
            source_manifest_blob=None,
            output_manifest=[],
            created_by="owner",
            session_id="s",
            job_id="job",
        )
    )
    returned = run(store.get_version(row["version_id"], aid))
    listed = run(store.list_versions(aid))
    for record in (row, returned, *listed):
        assert record["session_id"] == "s" and record["job_id"] == "job"
        assert "mission_id" not in record


def test_materialization_metadata_survives_the_read_filter():
    repo = ControlPlaneRepo()
    repo.register_artifact(
        session_id=None,
        artifact_id="file",
        created_by="writer",
        original_filename="file.txt",
        mime_type="text/plain",
        size_bytes=3,
        sha256="",
        storage_key="",
        data=b"log",
    )
    assert repo.materialize_artifact("file", "host", "session", "/path/file")
    assert repo.get_artifact("file")["last_materialized"]["session_id"] == "session"
