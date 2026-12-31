"""Session activity and explicit review references replace the retired aggregate timeline."""

import pytest

from herdr_engineering.control_plane import relations
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def test_session_delivery_evidence_remains_available_without_parent_records():
    repo = ControlPlaneRepo()
    sid = repo.create_session(agent_role="worker")
    repo.upsert_session(sid, status="working")
    repo.upsert_test_run("tr-1", session_id=sid, status="passed", kind="test")
    repo.upsert_build("bd-1", session_id=sid, status="succeeded")
    repo.upsert_review(
        "rv-1",
        session_id=sid,
        reviewer="alice",
        repository="github.com/org/app",
        pull_request_number=42,
        status="completed",
        verdict="needs-changes",
    )
    repo.add_review_finding("rv-1", severity="low", summary="nit")
    repo.upsert_pull_request(
        "pr-1",
        repository="github.com/org/app",
        number=42,
        url="https://github.com/org/app/pull/42",
        status="merged",
    )
    assert [e["sequence"] for e in repo.stream("session", sid)] == [0, 1]
    for key in ("tr-1", "bd-1"):
        assert repo.get_test_run(key)["session_id"] == sid
    [review] = relations.related(repo, "session", sid)["relations"]["review"]
    assert review["id"] == "rv-1" and "payload" not in review
    [pr] = relations.related(repo, "review", review["id"])["relations"]["pr"]
    assert pr["id"] == "pr-1" and pr["number"] == 42 and "payload" not in pr
    assert repo.get_pull_request("pr-1")["status"] == "merged"
    assert repo.get_pull_request("pr-1")["url"] == "https://github.com/org/app/pull/42"


def test_retired_timeline_is_not_callable():
    repo = ControlPlaneRepo()
    with pytest.raises(AttributeError):
        repo.mission_timeline("nope")
