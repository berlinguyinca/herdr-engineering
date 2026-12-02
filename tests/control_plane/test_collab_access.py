"""The access snapshot (access.json) and the spool of access requests from the lab doors."""
from __future__ import annotations

import hashlib
import json
import logging

import pytest

from herdr_engineering.control_plane.collab import (
    ApprovalPolicy,
    CollabError,
    CollabService,
    FileEventLog,
)
from herdr_engineering.control_plane.collab_access import (
    build_snapshot,
    read_requests,
    write_snapshot,
)
from tests.control_plane.test_collab import Clock
from tests.control_plane.test_collab_approval import OpenAuth, who


@pytest.fixture
def access(tmp_path):
    d = tmp_path / "access"
    d.mkdir()
    return d


@pytest.fixture
def s(tmp_path, access):
    return CollabService(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=Clock(),
                         approval=ApprovalPolicy(auto_groups=["local.dev", "Managers"]),
                         access_dir=access, access_operator="op")


def snap(access):
    return json.loads((access / "access.json").read_text())


def spool(access, door, user, **kw):
    d = access / "requests" / door
    d.mkdir(parents=True, exist_ok=True)
    body = {"user": user, "email": f"{user}@example.org", "door": door, "share_id": "sh1",
            "invited_by": "user-a", "at": 1.0, **kw}
    p = d / (hashlib.sha256(user.encode()).hexdigest()[:32] + ".json")
    p.write_text(json.dumps(body))
    return p


def test_build_snapshot_shape():
    out = build_snapshot({"bob": {"status": "pending"}}, "op", ["b", "a"], 5.0)
    assert out == {"version": 1, "written": 5.0, "operator": "op", "trusted_groups": ["a", "b"],
                   "people": {"bob": "pending", "op": "approved"}}


def test_snapshot_lists_every_user_and_operator(s, access):
    who(s, "bob")
    who(s, "lab")
    s.access_tick()
    got = snap(access)
    assert got["operator"] == "op" and got["trusted_groups"] == ["Managers", "local.dev"]
    assert got["people"] == {"bob": "pending", "lab": "approved", "op": "approved"}
    assert oct((access / "access.json").stat().st_mode & 0o777) == "0o644"


def test_snapshot_written_atomically_after_decision(s, access):
    who(s, "bob")
    s.access_tick()
    op = s.authenticate("Bearer t-op", None)
    op.admin = True
    s.decide_user(op, "bob", "approve", {})
    assert snap(access)["people"]["bob"] == "approved"      # no tick: the decision itself rewrote it
    assert [p.name for p in access.iterdir() if p.name.endswith(".tmp") or ".tmp" in p.name] == []
    s.decide_user(op, "bob", "revoke", {})
    assert snap(access)["people"]["bob"] == "revoked"


def test_snapshot_has_no_emails(s, access):
    who(s, "bob")
    s.access_tick()
    assert "@" not in (access / "access.json").read_text()


def test_ingested_request_carries_verified_email_and_can_be_approved(s, access):
    spool(access, "lab-cp", "newbie")
    assert s.ingest_access_requests() == 1
    op = s.authenticate("Bearer t-op", None)
    op.admin = True
    row = next(r for r in s.list_users(op)["users"] if r["user_id"] == "newbie")
    assert row["status"] == "pending" and row["email"] == "newbie@example.org"
    assert row["decided_by"] is None
    assert row["requested_via"] == {"door": "lab-cp", "share_id": "sh1", "invited_by": "user-a"}
    assert snap(access)["people"]["newbie"] == "pending"
    assert s.decide_user(op, "newbie", "approve", {})["status"] == "approved"
    assert snap(access)["people"]["newbie"] == "approved"


def test_ingest_is_idempotent(s, access):
    spool(access, "lab-host", "newbie")
    assert s.ingest_access_requests() == 1
    assert s.ingest_access_requests() == 0
    spool(access, "lab-cp", "newbie")                         # a second door asking: already known, left alone
    assert s.ingest_access_requests() == 0
    assert sum(1 for e in s._log if e["event_type"] == "user_registered") == 1


def test_ingest_leaves_known_users_alone(s, access):
    who(s, "bob")
    before = len(s._log)
    spool(access, "lab-cp", "bob", email="other@example.org")
    assert s.ingest_access_requests() == 0
    assert len(s._log) == before and s._user_email["bob"] == "bob@example.org"


def test_ingest_ignores_malformed_and_oversized_files(s, access, caplog):
    d = access / "requests" / "lab-cp"
    d.mkdir(parents=True)
    (d / "a.json").write_text("[1, 2]")
    (d / "b.json").write_text("{not json")
    (d / "c.json").write_text(json.dumps({"user": "big", "email": "big@example.org", "pad": "x" * 5000}))
    (d / "d.json").write_text(json.dumps({"user": "", "email": "x@example.org"}))
    (d / "e.json").write_text(json.dumps({"user": "noemail", "email": "nope"}))
    with caplog.at_level(logging.WARNING):
        assert read_requests(access) == []
        assert s.ingest_access_requests() == 0
    assert "skipping" in caplog.text
    assert not any(e["event_type"] == "user_registered" for e in s._log)


def test_write_snapshot_replaces_and_leaves_no_temp(access):
    write_snapshot(access, build_snapshot({}, "op", [], 1.0))
    write_snapshot(access, build_snapshot({"x": {"status": "denied"}}, "op", [], 2.0))
    assert snap(access)["people"]["x"] == "denied"
    assert [p.name for p in access.iterdir()] == ["access.json"]


def test_without_access_dir_nothing_is_written(tmp_path):
    svc = CollabService(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=Clock(),
                        approval=ApprovalPolicy(auto_groups=["local.dev"]))
    who(svc, "bob")
    svc.access_tick()
    assert svc.ingest_access_requests() == 0
    assert [p.name for p in tmp_path.iterdir()] == ["log"]


def test_symlinked_spool_file_is_skipped(s, access, tmp_path):
    real = spool(access, "lab-cp", "real")
    link = real.with_name("f" * 32 + ".json")
    link.symlink_to(real)
    assert [r.user for r in read_requests(access)] == ["real"]


def test_a_half_ingested_user_gets_the_email_on_retry(s, access):
    spool(access, "lab-cp", "half")
    real_commit = s._commit

    def flaky(event_type, payload):
        if event_type == "identity_linked":
            raise CollabError(503, "log unavailable")
        return real_commit(event_type, payload)

    s._commit = flaky
    assert s.ingest_access_requests() == 1
    assert "half" in s._users and not s._user_email.get("half")
    s._commit = real_commit
    s.ingest_access_requests()
    assert s._user_email["half"] == "half@example.org"
    s.ingest_access_requests()
    assert sum(1 for e in s._log if e["event_type"] == "identity_linked" and e["payload"]["user_id"] == "half") == 1


def test_an_existing_email_is_never_overwritten_by_a_request(s, access):
    spool(access, "lab-cp", "bob", email="other@example.org")
    who(s, "bob")
    s.ingest_access_requests()
    assert s._user_email["bob"] == "bob@example.org"


def test_seen_keys_are_forgotten_when_files_go(s, access):
    p = spool(access, "lab-cp", "gone")
    s.ingest_access_requests()
    assert s._access_seen
    p.unlink()
    s.ingest_access_requests()
    assert not s._access_seen


def test_file_count_per_read_is_capped(access, monkeypatch, caplog):
    from herdr_engineering.control_plane import collab_access
    monkeypatch.setattr(collab_access, "MAX_FILES_PER_READ", 2)
    for n in range(4):
        spool(access, "lab-cp", f"u{n}")
    with caplog.at_level(logging.WARNING):
        assert len(read_requests(access)) == 2
    assert "more than" in caplog.text


def _serve_collab_only(svc, access):
    import threading
    import time

    from herdr_engineering.control_plane.api import ControlPlaneServer
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    srv = ControlPlaneServer(ControlPlaneRepo(), host="127.0.0.1", port=0, collab=svc, allow_open=True,
                             public_port=0, public_host="127.0.0.1", collab_only=True, collab_require_https=True)
    srv.access_interval = 0.05
    t = threading.Thread(target=srv.serve, daemon=True)
    t.start()
    srv.wait_until_ready()
    return srv, t, time


def _until(time, check, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_collab_only_server_runs_the_access_loop_without_any_request(s, access):
    srv, t, time = _serve_collab_only(s, access)
    try:
        assert _until(time, lambda: (access / "access.json").exists())
        first = snap(access)["written"]
        s._now.t += 5                                         # the service clock is the test Clock
        assert _until(time, lambda: snap(access)["written"] > first)
        spool(access, "lab-cp", "newbie")
        assert _until(time, lambda: snap(access)["people"].get("newbie") == "pending")
        assert s._user_email["newbie"] == "newbie@example.org"
    finally:
        srv.shutdown()
        t.join(timeout=5)


def test_access_loop_survives_a_failing_team_sweep(tmp_path, access):
    """The access work has its own loop, so a persistent team-sweep failure cannot make access.json stale."""
    class Broken(CollabService):
        def sweep_team_roles(self):
            raise RuntimeError("persistent")

    svc = Broken(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=Clock(),
                 approval=ApprovalPolicy(auto_groups=["local.dev"]), access_dir=access, access_operator="op")
    srv, t, time = _serve_collab_only(svc, access)
    try:
        assert _until(time, lambda: (access / "access.json").exists())
    finally:
        srv.shutdown()
        t.join(timeout=5)
