"""Go-live: grandfather everyone who has access today into the access registry, dry run first."""
from __future__ import annotations

import json
import time

import pytest

from herdr_engineering import access_cli
from herdr_engineering.control_plane.collab import (
    ApprovalPolicy,
    CollabError,
    CollabService,
    FileEventLog,
)
from tests.control_plane.test_collab import Clock
from tests.control_plane.test_collab_approval import OpenAuth, call, who
from tests.control_plane.test_rooms_bootstrap import _stack

GROUP = "local.dev"
MEMBERS = ["op", "lab", "m1", "m2", "denied1", "kicked1", "gone"]


NOW = Clock().t


def write_members(path, members=MEMBERS, disabled=("gone",), group=GROUP, updated=NOW - 5):
    path.write_text(json.dumps({"updated": updated, "groups": {group: list(members)}, "disabled": list(disabled)}))
    return path


@pytest.fixture
def members(tmp_path):
    return write_members(tmp_path / "members.json")


@pytest.fixture
def access(tmp_path):
    d = tmp_path / "access"
    d.mkdir()
    return d


def make(tmp_path, access, members):
    return CollabService(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=Clock(),
                         approval=ApprovalPolicy(auto_groups=[GROUP, "Administrators", "Managers"]),
                         access_dir=access, access_operator="op", roster_path=members, roster_group=GROUP)


@pytest.fixture
def s(tmp_path, access, members):
    return make(tmp_path, access, members)


def go(s, apply=False, name=None, operator="op", digest="auto"):
    """A dry run, or an apply carrying the digest of a fresh dry run (what the CLI does)."""
    body = {"apply": apply}
    if apply:
        if digest == "auto":
            st, review = go(s, name=name, operator=operator)
            if st != 200:
                return st, review
            digest = review["digest"]
        if digest is not None:
            body["digest"] = digest
    return call(s, "POST", ["admin", "users", "go-live"], name, body, operator=operator)


def statuses(s):
    return {uid: u["status"] for uid, u in s._users.items()}


def seed(s):
    """bob and carol wait; denied1 was declined; kicked1 was removed; lab signed in with the group claim."""
    who(s, "bob")
    who(s, "carol")
    who(s, "lab")
    for uid, action in (("denied1", "deny"), ("kicked1", "kick"), ("revoked1", "revoke")):
        s._commit("user_registered", {"actor_user_id": uid, "actor_agent_id": None, "user_id": uid, "at": "t",
                                      "status": "pending", "decided_by": None, "action": "user.register",
                                      "outcome": "allowed", "project_ids": [], "resource_id": uid})
        assert call(s, "POST", ["admin", "users", uid, action], None, operator="op")[0] == 200


def test_go_live_dry_run_changes_nothing(s, access):
    seed(s)
    before, log = statuses(s), len(s._log)
    snap = access / "access.json"
    snap_bytes, snap_mtime = snap.read_bytes(), snap.stat().st_mtime_ns
    st, out = go(s)
    assert st == 200 and out["applied"] is False
    assert sorted(out["approve"]) == ["bob", "carol"] and sorted(out["register"]) == ["m1", "m2"]
    assert statuses(s) == before and len(s._log) == log
    assert snap.read_bytes() == snap_bytes and snap.stat().st_mtime_ns == snap_mtime


def test_go_live_approves_pending_and_registers_local_dev_members(s, access):
    seed(s)
    st, out = go(s, apply=True)
    assert st == 200 and out["applied"] is True
    got = statuses(s)
    assert all(got[u] == "approved" for u in ("bob", "carol", "m1", "m2", "op", "lab"))
    row = s._users["m1"]
    assert row["decided_by"] == "go-live" and row["reason"] == "grandfathered at go-live"
    assert s._users["bob"]["decided_by"] == "go-live" and s._users["bob"]["reason"] == "grandfathered at go-live"
    snap = json.loads((access / "access.json").read_text())       # the same republish a decision triggers
    assert snap["people"]["m1"] == "approved" and snap["people"]["bob"] == "approved"


def test_go_live_leaves_kicked_denied_disabled(s):
    seed(s)
    s._commit("user_decided", {"actor_user_id": "op", "actor_agent_id": None, "user_id": "lab", "at": "t",
                               "status": "disabled", "decided_by": "op", "reason": None, "action": "user.disable",
                               "outcome": "allowed", "project_ids": [], "resource_id": "lab"})
    st, out = go(s, apply=True)
    assert st == 200
    assert out["unchanged"]["kicked"] == ["kicked1"] and out["unchanged"]["denied"] == ["denied1"]
    assert out["unchanged"]["disabled"] == ["lab"] and out["unchanged"]["revoked"] == ["revoked1"]
    got = statuses(s)
    assert (got["kicked1"], got["denied1"], got["lab"], got["revoked1"]) == ("kicked", "denied", "disabled", "revoked")
    assert "kicked1" not in out["register"] and "denied1" not in out["register"]


def test_go_live_does_not_register_disabled_cognito_accounts(s):
    seed(s)
    st, out = go(s, apply=True)
    assert out["unchanged"]["account_disabled"] == ["gone"] and "gone" not in out["register"]
    assert "gone" not in s._users


def test_go_live_never_registers_the_operator_or_approved_twice(s):
    seed(s)
    st, out = go(s, apply=True)
    assert "op" not in out["register"] and "op" not in out["approve"] and "lab" not in out["register"]
    assert [e["payload"].get("user_id") for e in s._log if e["event_type"] == "user_registered"].count("op") == 0
    assert s._users["lab"]["decided_by"] == "auto:group"            # untouched: not re-decided by go-live


def test_go_live_reports_pending_users_with_disabled_accounts_outside_the_group(tmp_path, access):
    members = write_members(tmp_path / "members.json", ["op", "m1"], disabled=["bob", "m1"])
    s = make(tmp_path, access, members)
    who(s, "bob")                                                   # pending, not in the group list, account disabled
    st, out = go(s, apply=True)
    assert out["unchanged"]["account_disabled"] == ["bob", "m1"]
    assert "bob" not in out["approve"] and "m1" not in out["register"]
    assert s._users["bob"]["status"] == "pending"


def test_go_live_dry_run_enforces_the_user_cap_like_apply(s, monkeypatch):
    seed(s)
    monkeypatch.setattr("herdr_engineering.control_plane.collab.MAX_USERS", len(s._users) + 1)
    for apply in (False, True):
        st, out = go(s, apply=apply)
        assert st == 409 and "too many" in out["error"]
    assert "m1" not in s._users


def test_go_live_rejects_a_non_boolean_apply(s):
    seed(s)
    for bad in ("true", 1, None, "yes"):
        st, out = call(s, "POST", ["admin", "users", "go-live"], None, {"apply": bad}, operator="op")
        assert st == 400 and "apply" in out["error"]
    assert "m1" not in s._users


def test_go_live_refuses_a_stale_future_or_empty_member_list(tmp_path, access):
    cases = {"stale": dict(updated=NOW - 601), "future": dict(updated=NOW + 61), "empty": dict(members=[]),
             "no_stamp": dict(updated="soon")}
    for i, (name, kw) in enumerate(cases.items()):
        d = tmp_path / name
        d.mkdir()
        s = make(d, access, write_members(d / "members.json", **kw))
        for apply in (False, True):
            st, out = go(s, apply=apply, digest="0" * 64)
            assert st == 409 and "member list is unavailable" in out["error"], name
        assert "m1" not in s._users


def test_go_live_refuses_a_non_finite_stamp(tmp_path, access):
    for i, stamp in enumerate(("NaN", "Infinity", "-Infinity")):
        d = tmp_path / str(i)
        d.mkdir()
        p = d / "members.json"
        p.write_text(f'{{"updated": {stamp}, "groups": {{"{GROUP}": ["m1"]}}, "disabled": []}}')
        s = make(d, access, p)
        st, out = go(s, digest="0" * 64)
        assert st == 409 and "member list is unavailable" in out["error"], stamp


def test_go_live_refuses_a_stamp_too_large_for_a_float(tmp_path, access):
    p = tmp_path / "members.json"
    p.write_text(f'{{"updated": {10**400}, "groups": {{"{GROUP}": ["m1"]}}, "disabled": []}}')
    st, out = go(make(tmp_path, access, p), digest="0" * 64)
    assert st == 409 and "member list is unavailable" in out["error"]


def test_cli_prints_applied_only_when_the_server_says_so(capsys):
    import http.server
    import threading

    answer = {"applied": False, "approve": [], "register": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        argv = ["go-live", "--apply", "--digest", "a" * 64, "--operator-url", f"http://127.0.0.1:{server.server_port}"]
        assert access_cli.main(argv) == 1
        assert "applied" not in capsys.readouterr().out
        answer["applied"] = True
        assert access_cli.main(argv) == 0
        assert "applied" in capsys.readouterr().out
    finally:
        server.shutdown()
        server.server_close()


def test_go_live_apply_needs_the_reviewed_digest(s):
    seed(s)
    st, review = go(s)
    assert len(review["digest"]) == 64
    assert go(s, apply=True, digest=None)[0] == 400
    assert go(s, apply=True, digest="0" * 64)[0] == 409
    assert "m1" not in s._users
    assert go(s, apply=True, digest=review["digest"])[0] == 200


def test_go_live_apply_refuses_when_the_list_changed_since_the_dry_run(s):
    seed(s)
    st, review = go(s)
    who(s, "mal")                                              # becomes pending after the review
    log = len(s._log)
    st, out = go(s, apply=True, digest=review["digest"])
    assert st == 409 and "changed since the dry run" in out["error"]
    assert len(s._log) == log and s._users["mal"]["status"] == "pending" and "m1" not in s._users


def test_go_live_flags_pending_users_without_a_verified_email(s):
    who(s, "bob")                                                   # who() links an email
    s._commit("user_registered", {"actor_user_id": "noemail", "actor_agent_id": None, "user_id": "noemail",
                                  "at": "t", "status": "pending", "decided_by": None, "action": "user.register",
                                  "outcome": "allowed", "project_ids": [], "resource_id": "noemail"})
    st, out = go(s)
    assert "noemail" in out["approve"] and out["approve_without_email"] == ["noemail"]


def test_go_live_skips_invalid_ids_and_only_counts_them(tmp_path, access):
    bad = ["bad id", "x" * 200, "ctl\x1b[31m", ""]
    s = make(tmp_path, access, write_members(tmp_path / "members.json", ["m1", *bad], disabled=[]))
    st, out = go(s, apply=True)
    assert out["register"] == ["m1"] and out["unchanged"]["invalid_id"] == 4
    assert "m1" in s._users and "bad id" not in s._users and "" not in s._users


def test_go_live_a_failed_invite_delivery_still_flushes_and_can_be_retried(s, access, monkeypatch):
    seed(s)
    def boom(*a, **k):
        raise RuntimeError("delivery down")
    monkeypatch.setattr(s, "_deliver_pending", boom)
    st, out = go(s, apply=True)
    assert st == 200 and s._users["bob"]["status"] == "approved"
    assert json.loads((access / "access.json").read_text())["people"]["bob"] == "approved"


def test_go_live_idempotent(s):
    seed(s)
    go(s, apply=True)
    log = len(s._log)
    st, out = go(s, apply=True)
    assert st == 200 and out["approve"] == [] and out["register"] == [] and out["applied"] is True
    assert len(s._log) == log


def test_go_live_requires_operator_listener(s):
    who(s, "lab")                                    # approved by group, but not the operator
    assert go(s, apply=True, name="lab", operator=None)[0] == 404
    assert "m1" not in s._users


def test_go_live_without_members_file_refuses(tmp_path, access):
    s = make(tmp_path, access, tmp_path / "missing.json")
    seed_user = who(s, "bob")
    assert seed_user.status == "pending"
    for apply in (False, True):
        st, out = go(s, apply=apply)
        assert st == 409 and "member list is unavailable" in out["error"]
    assert s._users["bob"]["status"] == "pending"


def test_go_live_unreadable_or_wrong_group_members_file_refuses(tmp_path, access):
    for i, text in enumerate(("{not json", json.dumps({"updated": 1.0, "groups": {"other": ["x"]}}))):
        p = tmp_path / "bad.json"
        p.write_text(text)
        (tmp_path / str(i)).mkdir()
        s = make(tmp_path / str(i), access, p)
        st, out = go(s)
        assert st == 409 and "member list is unavailable" in out["error"]


def test_go_live_with_no_roster_configured_refuses(tmp_path, access):
    s = CollabService(OpenAuth(), sink=FileEventLog(str(tmp_path / "log")), now=Clock(),
                      approval=ApprovalPolicy(auto_groups=[GROUP]), access_dir=access, access_operator="op")
    assert go(s)[0] == 409


def test_go_live_service_raises_for_non_operator(s):
    pr = who(s, "lab")
    with pytest.raises(CollabError) as e:
        s.go_live(pr, False)
    assert e.value.status == 404


# ---- the CLI, against the real operator listener
@pytest.fixture
def stack(tmp_path):
    members = write_members(tmp_path / "members.json", ["alice", "m1", "m2"], disabled=[], updated=time.time())
    yield from _stack(tmp_path, approval=ApprovalPolicy(auto_groups=[GROUP]), roster_path=members, roster_group=GROUP)


def digest_of(out):
    return next(ln.split()[-1] for ln in out.splitlines() if "--digest" in ln)


def sign_in_as_bob(stack):
    """bob has no trusted group, so his first sign-in on the public listener makes him pending."""
    from tests.control_plane.test_collab import TOKENS as STATIC
    from tests.control_plane.test_collab_operator import call as http
    st, _ = http(stack.public, "GET", "/api/v1/collab/me",
                 headers={"Authorization": f"Bearer {STATIC['bob']}", "X-Forwarded-Proto": "https"})
    assert st == 200


def test_cli_dry_run_prints_the_digest_and_apply_commits_that_list(stack, capsys):
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    out = capsys.readouterr().out
    assert "m1" in out and "register" in out and "dry run" in out and "@" not in out
    assert f"herdr-eng access go-live --apply --digest {digest_of(out)}" in out
    assert access_cli.main(["go-live", "--apply", "--digest", digest_of(out), "--operator-url", stack.url]) == 0
    assert "applied" in capsys.readouterr().out
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    assert "m1" not in capsys.readouterr().out                      # nothing left to do


def test_cli_apply_without_a_valid_digest_is_refused_before_any_request(stack, capsys):
    for argv in (["--apply"], ["--apply", "--digest", "abc"], ["--apply", "--digest", "A" * 64]):
        assert access_cli.main(["go-live", *argv, "--operator-url", stack.url]) != 0
        assert "digest" in capsys.readouterr().err
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    assert "m1" in capsys.readouterr().out                          # still unregistered


def test_cli_apply_with_a_stale_digest_commits_nothing(stack, capsys):
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    digest = digest_of(capsys.readouterr().out)
    sign_in_as_bob(stack)                                           # someone becomes pending after the review
    assert access_cli.main(["go-live", "--apply", "--digest", digest, "--operator-url", stack.url]) == 1
    assert "the list changed since the dry run; run it again" in capsys.readouterr().err
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    out = capsys.readouterr().out
    assert "m1" in out and "register" in out                        # nothing was committed


def test_cli_strips_control_characters_and_hides_ids_with_an_at_sign(tmp_path, capsys):
    members = write_members(tmp_path / "m.json", ["alice", "m1", "ann@example.org"], disabled=[], updated=time.time())
    gen = _stack(tmp_path, approval=ApprovalPolicy(auto_groups=[GROUP]), roster_path=members, roster_group=GROUP)
    st = next(gen)
    try:
        assert access_cli.main(["go-live", "--operator-url", st.url]) == 0
        out = capsys.readouterr().out
        assert access_cli.main(["go-live", "--apply", "--digest", digest_of(out), "--operator-url", st.url]) == 0
        out += capsys.readouterr().out
        assert "m1" in out and "@" not in out and "example.org" not in out
        assert "\x1b" not in access_cli.clean("a\x1b[31mb\n")
    finally:
        gen.close()


def test_cli_reports_409_when_the_member_list_is_unavailable(tmp_path, capsys):
    gen = _stack(tmp_path, approval=ApprovalPolicy(auto_groups=[GROUP]), roster_path=tmp_path / "nope.json",
                 roster_group=GROUP)
    st = next(gen)
    try:
        assert access_cli.main(["go-live", "--operator-url", st.url]) == 1
        assert "member list is unavailable" in capsys.readouterr().err
    finally:
        gen.close()
