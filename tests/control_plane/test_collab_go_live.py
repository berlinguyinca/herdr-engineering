"""Go-live: grandfather everyone who has access today into the access registry, dry run first."""
from __future__ import annotations

import json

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


def write_members(path, members=MEMBERS, disabled=("gone",), group=GROUP):
    path.write_text(json.dumps({"updated": 1.0, "groups": {group: list(members)}, "disabled": list(disabled)}))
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


def go(s, apply=False, name=None, operator="op"):
    return call(s, "POST", ["admin", "users", "go-live"], name, {"apply": apply}, operator=operator)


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
    st, out = go(s)
    assert st == 200 and out["applied"] is False
    assert sorted(out["approve"]) == ["bob", "carol"] and sorted(out["register"]) == ["m1", "m2"]
    assert statuses(s) == before and len(s._log) == log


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
    members = write_members(tmp_path / "members.json", ["alice", "m1", "m2"], disabled=[])
    yield from _stack(tmp_path, approval=ApprovalPolicy(auto_groups=[GROUP]), roster_path=members, roster_group=GROUP)


def test_cli_dry_run_then_apply_prints_ids_and_actions_only(stack, capsys):
    assert access_cli.main(["go-live", "--operator-url", stack.url]) == 0
    out = capsys.readouterr().out
    assert "m1" in out and "register" in out and "dry run" in out and "@" not in out
    assert access_cli.main(["go-live", "--apply", "--operator-url", stack.url]) == 0
    out = capsys.readouterr().out
    assert "m1" in out and "applied" in out and "@" not in out
    assert access_cli.main(["go-live", "--apply", "--operator-url", stack.url]) == 0
    assert "m1" not in capsys.readouterr().out                      # idempotent: nothing left to do


def test_cli_reports_409_when_the_member_list_is_unavailable(tmp_path, capsys):
    gen = _stack(tmp_path, approval=ApprovalPolicy(auto_groups=[GROUP]), roster_path=tmp_path / "nope.json",
                 roster_group=GROUP)
    st = next(gen)
    try:
        assert access_cli.main(["go-live", "--operator-url", st.url]) == 1
        assert "member list is unavailable" in capsys.readouterr().err
    finally:
        gen.close()
