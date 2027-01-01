# ruff: noqa: F811  (pytest fixtures are imported by name from registry_pg)
"""The operator Access API over real HTTP: a real collab service on its operator listener, the real cp-web handler that
reaches it through ``collab_operator_url``, and a real PostgreSQL (all migrations). No mocks."""
import json
import os
import threading
from contextlib import contextmanager

import asyncpg
import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.artifact_acl import ArtifactAcl
from herdr_engineering.control_plane.artifact_adapter import SyncArtifactAdapter
from herdr_engineering.control_plane.artifact_members_api import MemberAdmin
from herdr_engineering.control_plane.artifact_share_api import (
    _call,
    approve_share,
    share_settings_config,
)
from herdr_engineering.control_plane.artifact_shares import ShareStore
from herdr_engineering.control_plane.artifacts import ArtifactStore
from herdr_engineering.control_plane.collab import ApprovalPolicy, CollabService, FileEventLog
from herdr_engineering.control_plane.collab_cognito import MEMBERS_MAX_AGE
from herdr_engineering.control_plane.publication import (
    PrivateOnlyExposureProvider,
    PublicationController,
)
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.registry_pg import FakeBlobs, registry_pg  # noqa: F401 - imported fixture
from tests.control_plane.test_artifact_members_api import Env
from tests.control_plane.test_collab import Clock
from tests.control_plane.test_collab_approval import OpenAuth, who

OPERATOR = "op"
GROUP = "local.dev"            # the configured member group of this test service
HOST = "100.64.0.9:8082"


def write_roster(path, updated, groups=None):
    path.write_text(json.dumps({"updated": updated, "groups": groups or {GROUP: ["lab", OPERATOR],
                                                                          "Administrators": ["adm"]}}))


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(srv):
    thread = threading.Thread(target=srv.serve, daemon=True)
    thread.start()
    srv.wait_until_ready()
    return thread


class Stack:
    """cp-web (``env.server``) in front of the collab operator listener; ``svc`` is the collab service behind it."""

    def __init__(self, env, svc, clock):
        self.env, self.svc, self.clock = env, svc, clock

    def get(self, path, key="owner-key"):
        return self.env.req(path, key=key)

    def post(self, path, body=None, key="owner-key"):
        return self.env.req(path, key=key, body={} if body is None else body, method="POST")

    def share(self, owner, emails, aid_vid, approve=True):
        row = _call(self.env.shares, "create", artifact_id=aid_vid[0], version_id=aid_vid[1], audience="lab",
                    created_by=owner, allow_emails=emails, member_emails=frozenset(emails), member_groups=frozenset())
        if approve:
            approve_share(self.env.server, row, approved_by=owner)
        return row["share_id"]

    def share_states(self):
        return {r["share_id"]: r["state"] for r in self.env.sql("SELECT share_id, state FROM artifact_shares")}


@contextmanager
def stack(pg, root, tmp_path):
    clock = Clock()
    roster = tmp_path / "members.json"
    write_roster(roster, clock.t)
    svc = CollabService(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=clock, member_group=GROUP,
                        roster_path=roster, roster_group=GROUP, approval=ApprovalPolicy(auto_groups=[GROUP, "Administrators"]))
    port = free_port()
    only = ControlPlaneServer(ControlPlaneRepo(), host="127.0.0.1", port=0, collab=svc, allow_open=True,
                              public_port=0, public_host="127.0.0.1", collab_only=True, collab_require_https=True,
                              operator_port=port, operator_user=OPERATOR, operator_email=f"{OPERATOR}@example.org",
                              operator_hosts=[HOST, f"127.0.0.1:{port}", f"0.0.0.0:{port}"])
    only_thread = serve(only)
    blobs = FakeBlobs()

    async def registry():
        return ArtifactStore(await asyncpg.connect(pg["dsn"]), blobs)

    async def shares():
        return ShareStore(await asyncpg.connect(pg["dsn"]), lock_connect=lambda: asyncpg.connect(pg["dsn"]))

    async def admin():
        return MemberAdmin(await asyncpg.connect(pg["dsn"]))

    reg, sh, adm = SyncArtifactAdapter(registry), SyncArtifactAdapter(shares), SyncArtifactAdapter(admin)
    web = ControlPlaneServer(ControlPlaneRepo(), api_keys={"owner-key": "operator", "viewer-key": "viewer"},
                             artifact_store=reg, artifact_acl=ArtifactAcl(), rustfs=blobs, share_store=sh,
                             shares_root=root, member_admin=adm,
                             share_settings=share_settings_config(None, public_url="https://share.example.org"),
                             publication_controller=PublicationController(provider=PrivateOnlyExposureProvider()),
                             collab_operator_url=f"http://127.0.0.1:{only.operator_port}")
    web_thread = serve(web)
    env = Env(pg, blobs, root)
    env.base, env.server, env.shares = f"http://127.0.0.1:{web.port}", web, sh
    try:
        yield Stack(env, svc, clock)
    finally:
        web.shutdown()
        only.shutdown()
        for adapter in (reg, sh, adm):
            adapter.close()
        web_thread.join(timeout=5)
        only_thread.join(timeout=5)


@pytest.fixture
def s(registry_pg, tmp_path):
    root = tmp_path / "shares"
    root.mkdir()
    with stack(registry_pg, root, tmp_path) as value:
        value.env.sql("TRUNCATE artifacts, artifact_acl, artifact_shares, artifact_member_usage,"
                      " artifact_member_events, artifact_blobs CASCADE")
        who(value.svc, "bob")                       # waits for approval
        who(value.svc, "lab")                       # member group: approved on sight
        who(value.svc, "carol")                     # waits, then the operator approves
        value.svc.dispatch("POST", ["admin", "users", "carol", "approve"], {}, {}, "", None, operator=OPERATOR)
        yield value


def people(body):
    return {r["user_id"]: r for r in body["waiting"] + body["everyone"]}


def test_access_requires_operator_key(s):
    for path, body, method in (("/api/v1/access", None, None), ("/api/v1/access/people/bob", None, None),
                               ("/api/v1/access/people/bob/approve", {}, "POST")):
        assert s.env.req(path, key="viewer-key", body=body, method=method)[0] == 403
        assert s.env.req(path, key="nobody", body=body, method=method)[0] in {401, 403}
    assert s.svc._users["bob"]["status"] == "pending"


def test_access_lists_waiting_and_everyone(s):
    status, body = s.get("/api/v1/access")
    assert status == 200
    assert [r["user_id"] for r in body["waiting"]] == ["bob"]
    assert {r["user_id"] for r in body["everyone"]} == {"lab", "carol", OPERATOR}
    assert body["plan2"] == {"assistant": "not available yet"}
    assert body["counts"]["pending"] == 1 and body["counts"]["approved"] == 3
    bob = people(body)["bob"]
    assert set(bob) == {"user_id", "email", "status", "why", "requested_via", "doors", "groups", "links_created"}
    assert bob["email"] == "bob@example.org" and bob["status"] == "pending"
    assert bob["doors"] == {"collab": "pending", "member_web": "no", "lab_links": {"invited_to": 0}}


def test_access_row_why_trusted_and_approved_by(s):
    rows = people(s.get("/api/v1/access")[1])
    assert rows[OPERATOR]["why"] == "operator"
    assert rows["lab"]["why"] == f"trusted:{GROUP}"
    assert rows["carol"]["why"].startswith(f"approved by {OPERATOR} at ")
    assert rows["bob"]["why"] == "waiting"
    assert rows["lab"]["doors"]["member_web"] == "admitted"
    assert rows["carol"]["doors"]["member_web"] == "no"        # approved, but not in the member group


def test_fresh_roster_gives_groups_and_says_ok(s):
    status, body = s.get("/api/v1/access")
    assert status == 200 and body["roster"] == "ok"
    assert people(body)["lab"]["why"] == f"trusted:{GROUP}"


def test_a_stale_roster_trusts_no_group_and_says_so(s):
    s.clock.t += MEMBERS_MAX_AGE + 10
    status, body = s.get("/api/v1/access")
    lab = people(body)["lab"]
    assert body["roster"] == "stale"
    assert lab["doors"]["collab"] == "approved" and lab["doors"]["member_web"] == "no"
    assert not lab["why"].startswith("trusted")


def test_a_missing_roster_is_unavailable(s, tmp_path):
    (tmp_path / "members.json").unlink()
    body = s.get("/api/v1/access")[1]
    assert body["roster"] == "unavailable" and people(body)["lab"]["doors"]["member_web"] == "no"


def test_a_roster_that_lists_the_group_without_them_beats_a_fresh_claim(s, tmp_path):
    write_roster(tmp_path / "members.json", s.clock.t, {GROUP: [OPERATOR, "carol"]})
    lab = people(s.get("/api/v1/access")[1])["lab"]          # lab still has a fresh sign-in claim for GROUP
    assert lab["doors"]["member_web"] == "no" and not lab["why"].startswith("trusted")


def test_claims_cover_only_the_groups_the_roster_does_not_list(s, tmp_path):
    who(s.svc, "adm")                                         # signs in with the Administrators claim
    write_roster(tmp_path / "members.json", s.clock.t, {GROUP: ["lab", OPERATOR]})    # roster silent on Administrators
    body = s.get("/api/v1/access")[1]
    assert body["roster"] == "ok" and people(body)["adm"]["why"] == "trusted:Administrators"
    s.clock.t += s.svc.member_groups_ttl + 10                 # the claim is now older than its TTL
    write_roster(tmp_path / "members.json", s.clock.t, {GROUP: ["lab", OPERATOR]})
    adm = people(s.get("/api/v1/access")[1])["adm"]
    assert not adm["why"].startswith("trusted")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_revoke_that_cannot_remove_a_link_says_to_run_it_again(s):
    carol = s.env.artifact(owner="member:carol")
    mine = s.share("member:carol", ["x@example.org"], carol)
    token_dir = next(s.env.root.rglob("state.json")).parent
    token_dir.chmod(0o500)                                    # the served state cannot be deleted
    try:
        status, out = s.post("/api/v1/access/people/carol/revoke")
        assert status == 502 and out["error"] == (
            "access revoked in collab; revoking links failed \u2014 run revoke again")
        assert s.svc._users["carol"]["status"] == "revoked"
    finally:
        token_dir.chmod(0o700)
    status, out = s.post("/api/v1/access/people/carol/revoke")     # the retry finishes the job
    assert status == 200 and out["links_revoked"] == 1 and s.share_states() == {mine: "revoked"}


def test_person_detail_has_history_for_that_person_only(s):
    status, body = s.get("/api/v1/access/people/carol")
    assert status == 200 and body["row"]["user_id"] == "carol"
    assert body["history"] and {h["user_id"] for h in body["history"]} == {"carol"}
    assert s.get("/api/v1/access/people/nobody-here")[0] == 404


def test_lab_links_count_live_shares_inviting_the_email(s):
    aid_vid = s.env.artifact(owner="member:lab")
    s.share("member:lab", ["bob@example.org"], aid_vid)
    assert s.share_states() and s.share("member:lab", ["bob@example.org"], aid_vid, approve=False)
    assert people(s.get("/api/v1/access")[1])["bob"]["doors"]["lab_links"] == {"invited_to": 1}


def test_revoke_revokes_control_plane_shares_created_by_person(s):
    carol = s.env.artifact(owner="member:carol")
    lab = s.env.artifact(owner="member:lab")
    mine = s.share("member:carol", ["x@example.org"], carol)
    theirs = s.share("member:lab", ["x@example.org"], lab)
    status, out = s.post("/api/v1/access/people/carol/revoke", {"reason": "left the lab"})
    assert status == 200 and out["links_revoked"] == 1
    assert out["row"]["status"] == "revoked" and out["row"]["doors"]["collab"] == "revoked"
    assert s.share_states() == {mine: "revoked", theirs: "live"}
    kinds = s.env.sql("SELECT kind FROM artifact_share_events WHERE share_id=$1 AND kind='revoked'", mine)
    assert len(kinds) == 1
    assert not s.env.bundle(mine)


def test_disable_keeps_shares(s):
    lab = s.env.artifact(owner="member:lab")
    kept = s.share("member:lab", ["x@example.org"], lab)
    status, out = s.post("/api/v1/access/people/lab/disable")
    assert status == 200 and out["links_revoked"] == 0 and out["row"]["status"] == "disabled"
    assert s.share_states() == {kept: "live"}
    status, out = s.post("/api/v1/access/people/lab/enable")
    assert status == 200 and out["row"]["status"] == "approved"


def test_actions_are_validated_and_collab_errors_pass_through(s):
    assert s.post("/api/v1/access/people/bob/kick")[0] == 404          # not an Access action
    assert s.post("/api/v1/access/people/bob/enable")[0] == 409        # collab: that person is not disabled
    assert s.post("/api/v1/access/people/bob/deny", {"reason": "x" * 300})[0] == 400
    assert s.post("/api/v1/access/people/bob/deny", {"bogus": 1})[0] == 400
    assert s.post("/api/v1/access/people/bob/deny", {"reason": "not a lab member"})[0] == 200
    assert s.svc._users["bob"]["status"] == "denied"


def test_access_capability_advertised(s):
    status, health = s.get("/api/v1/health")
    assert status == 200 and "access" in health["capabilities"]
    assert "access" not in ControlPlaneServer(ControlPlaneRepo(), allow_open=True)._capabilities()


def test_row_counts_the_live_links_the_person_created(s):
    carol = s.env.artifact(owner="member:carol")
    lab = s.env.artifact(owner="member:lab")
    s.share("member:carol", ["x@example.org"], carol)
    s.share("member:carol", ["y@example.org"], carol)
    s.share("member:carol", ["z@example.org"], carol, approve=False)        # pending: revoke closes it too
    s.share("member:lab", ["x@example.org"], lab)
    rows = people(s.get("/api/v1/access")[1])
    assert (rows["carol"]["links_created"], rows["lab"]["links_created"], rows["bob"]["links_created"]) == (3, 1, 0)
    assert s.get("/api/v1/access/people/carol")[1]["row"]["links_created"] == 3


def test_links_created_is_what_revoke_closes(s):
    carol = s.env.artifact(owner="member:carol")
    for emails, approve in ((["a@example.org"], True), (["b@example.org"], True), (["c@example.org"], False)):
        s.share("member:carol", emails, carol, approve=approve)
    gone = s.share("member:carol", ["d@example.org"], carol)
    s.env.sql("UPDATE artifact_shares SET state='revoked' WHERE share_id=$1", gone)       # already closed: not counted
    shown = s.get("/api/v1/access/people/carol")[1]["row"]["links_created"]
    status, out = s.post("/api/v1/access/people/carol/revoke")
    assert status == 200 and shown == out["links_revoked"] == 3
