"""Lab links on share-public are blocked until the operator approves the recipient (access registry, enforce on)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from herdr_engineering.control_plane.collab_access import (
    build_snapshot,
    read_requests,
    write_snapshot,
)
from tests.control_plane.test_share_annotate import (
    api,
    create_body,
    good_headers,
    session,
)
from tests.control_plane.test_share_lab import (
    LAB_ALLOW,
    NOW0,
    access,
    ident,
    lab_config,
    open_session,
)
from tests.control_plane.test_share_public import TOKEN, Env

OPERATOR = "operator-id"


class Door:
    """A real share-public with enforce on: a real access dir, a real spool directory, the injected clock NOW0."""

    def __init__(self, tmp_path: Path, people: dict[str, str] | None, *, enforce: bool = True, trusted=()):
        self.access = tmp_path / "access"
        self.spool = self.access / "requests" / "lab-cp"
        self.spool.mkdir(parents=True)
        if people is not None:
            self.publish(people, trusted)
        cfg = lab_config(tmp_path)
        cfg.update(access_dir=self.access, access_spool_dir=self.spool, access_enforce=enforce)
        self.env = Env(tmp_path, audience="lab", expires_in=None, config_extra=cfg,
                       state_extra={**LAB_ALLOW, "created_by": "member:owner-1"})

    def publish(self, people: dict[str, str], trusted=()) -> None:
        users = {uid: {"status": status} for uid, status in people.items()}
        write_snapshot(self.access, build_snapshot(users, OPERATOR, trusted, NOW0))
        path = self.access / "access.json"
        bump = path.stat().st_mtime_ns + 1_000_000_000          # a rewrite always changes the mtime the reader watches
        os.utime(path, ns=(bump, bump))

    def events(self) -> list[dict]:
        return [json.loads(x) for x in self.env.event_lines()]

    def close(self) -> None:
        self.env.close()


@pytest.fixture
def make_door(tmp_path):
    doors = []

    def make(people, **kw):
        d = Door(tmp_path, people, **kw)
        doors.append(d)
        return d

    yield make
    for d in doors:
        d.close()


def uniform_404(door: Door) -> tuple[int, bytes]:
    status, _, body = door.env.request("GET", "/nothing-here")
    assert status == 404
    return status, body


def test_lab_unapproved_recipient_gets_awaiting_approval_and_is_spooled(make_door):
    door = make_door({})
    a, i = access("alice"), ident("alice")
    status, headers, body = open_session(door.env, a, i)
    assert status == 403
    assert json.loads(body) == {"status": "awaiting_approval"}
    assert headers["content-type"] == "application/json" and headers["cache-control"] == "no-store"
    assert "set-cookie" not in headers
    assert TOKEN.encode() not in body and a.encode() not in body and i.encode() not in body
    [req] = read_requests(door.access)
    assert (req.user, req.email, req.door, req.share_id, req.invited_by) == (
        "alice", "alice@lab.example", "lab-cp", "shr-1", "member:owner-1")
    denied = [e for e in door.events() if e["kind"] == "denied"]
    assert [e["detail"] for e in denied] == [{"reason": "awaiting_approval"}]
    assert (a not in json.dumps(denied)) and (i not in json.dumps(denied))


def test_lab_pending_recipient_is_rate_limited_at_session(make_door):
    from herdr_engineering.control_plane.share_public import SESSION_PER_SHARE_PER_MINUTE

    door = make_door({})
    a, i = access("alice"), ident("alice")
    statuses = [open_session(door.env, a, i)[0] for _ in range(SESSION_PER_SHARE_PER_MINUTE + 2)]
    assert statuses[:SESSION_PER_SHARE_PER_MINUTE] == [403] * SESSION_PER_SHARE_PER_MINUTE
    assert statuses[SESSION_PER_SHARE_PER_MINUTE:] == [404, 404]
    assert len(read_requests(door.access)) == 1


def test_lab_approved_recipient_admitted(make_door):
    door = make_door({"alice": "approved"})
    status, headers, body = open_session(door.env)
    assert status == 200 and "landing" in json.loads(body) and "set-cookie" in headers
    assert read_requests(door.access) == []


def test_lab_trusted_group_member_admitted_without_approval(make_door):
    door = make_door({}, trusted=("Readers",))
    status, _, _ = open_session(door.env, access("alice", groups=("Readers",)), ident("alice"))
    assert status == 200 and read_requests(door.access) == []


@pytest.mark.parametrize("status_word", ["disabled", "denied", "kicked", "revoked"])
def test_lab_revoked_recipient_gets_uniform_404(make_door, status_word):
    door = make_door({"alice": status_word})
    reference = uniform_404(door)
    status, headers, body = open_session(door.env)
    assert (status, body) == reference
    assert "set-cookie" not in headers
    assert [e["detail"] for e in door.events() if e["kind"] == "denied"] == [{"reason": "access_blocked"}]
    assert read_requests(door.access) == []


def test_lab_unavailable_registry_gets_uniform_404(make_door):
    door = make_door(None)                       # no access.json at all
    reference = uniform_404(door)
    status, _, body = open_session(door.env)
    assert (status, body) == reference
    assert [e["detail"] for e in door.events() if e["kind"] == "denied"] == [{"reason": "access_unavailable"}]
    assert read_requests(door.access) == []


def test_lab_a_full_spool_still_answers_awaiting_approval(make_door):
    door = make_door({})
    for n in range(500):
        f = door.spool / f"{n:032x}.json"
        f.write_text("{}")
        os.utime(f, (NOW0, NOW0))              # fresh by the server's injected clock, so the hourly prune keeps them
    status, _, body = open_session(door.env)
    assert status == 403 and json.loads(body) == {"status": "awaiting_approval"}
    assert len(list(door.spool.glob("*.json"))) == 500


def test_lab_session_ends_after_disable(make_door):
    door = make_door({"alice": "approved"})
    sess = session()
    body = create_body()
    status, _, _ = door.env.request("POST", api(sess), good_headers(sess, body), body)
    assert status in (200, 201, 202)
    status, _, _ = door.env.request("GET", f"/s/{TOKEN}/k/{sess}/f/index.html")
    assert status == 200
    door.publish({"alice": "disabled"})
    status, _, _ = door.env.request("POST", api(sess), good_headers(sess, body), body)
    assert status == 404
    status, _, _ = door.env.request("GET", f"/s/{TOKEN}/k/{sess}/f/index.html")
    assert status == 404
    reasons = [e["detail"]["reason"] for e in door.events() if e["kind"] == "denied"]
    assert reasons.count("access_blocked") >= 1


def test_lab_unchanged_when_enforce_off(make_door):
    door = make_door({"alice": "disabled"}, enforce=False)
    status, _, body = open_session(door.env)
    assert status == 200 and "landing" in json.loads(body)
    assert read_requests(door.access) == []
    assert door.env.server.lab.access is None


def test_the_spool_name_is_the_users_hash(make_door):
    door = make_door({})
    open_session(door.env)
    assert [p.name for p in door.spool.glob("*.json")] == [hashlib.sha256(b"alice").hexdigest()[:32] + ".json"]


COPY = ("Your request to open this is with the operator. You will be able to open the link once they approve you.")


def test_both_share_js_copies_show_the_awaiting_approval_copy_and_stay_in_step():
    root = Path(__file__).resolve().parents[2]
    cp = (root / "herdr_engineering/control_plane/share_static/share.js").read_text()
    host = (root / "herdr_artifact_host/share_static/share.js").read_text()
    for text in (cp, host):
        assert COPY in text and "awaiting_approval" in text and "r.status === 403" in text
    # the two copies differ only in the host's nonce handling
    def strip(t: str) -> list[str]:
        return [ln for ln in t.splitlines() if "nonce" not in ln and "X-Id-Token" not in ln and "openShare(" not in ln and "pending.verifier" not in ln
                and "JSON.stringify({ state" not in ln]
    assert strip(cp) == strip(host)


def _minted(door: Door, groups=("Readers",)) -> str:
    status, _, body = open_session(door.env, access("alice", groups=groups), ident("alice"))
    assert status == 200
    return json.loads(body)["landing"].split("/k/")[1].split("/")[0]


def test_trusted_group_member_can_read_and_annotate(make_door):
    door = make_door({}, trusted=("Readers",))
    sess = _minted(door)
    body = create_body()
    assert door.env.request("GET", f"/s/{TOKEN}/k/{sess}/f/index.html")[0] == 200
    status, _, _ = door.env.request("POST", api(sess), good_headers(sess, body), body)
    assert status in (200, 201, 202)


def test_de_trusted_member_loses_reads_and_writes(make_door):
    door = make_door({}, trusted=("Readers",))
    sess = _minted(door)
    body = create_body()
    door.publish({}, trusted=("Other",))
    assert door.env.request("GET", f"/s/{TOKEN}/k/{sess}/f/index.html")[0] == 404
    assert door.env.request("POST", api(sess), good_headers(sess, body), body)[0] == 404


def test_unregistered_holder_of_a_session_from_before_enforcement_loses_reads(make_door):
    door = make_door({})                             # nobody approved; the session has no groups (older format)
    old = session()
    assert door.env.request("GET", f"/s/{TOKEN}/k/{old}/f/index.html")[0] == 404


def test_session_group_field_round_trips_and_old_sessions_parse():
    from herdr_engineering.control_plane.share_session import check_session, mint_session
    from tests.control_plane.test_share_lab import SECRET
    s = mint_session(SECRET, "shr-1", "alice", NOW0 + 100, email="a@lab.example", basis="g", groups=("A", "B"))
    assert check_session(SECRET, "shr-1", s, NOW0)["groups"] == ("A", "B")
    assert check_session(SECRET, "shr-1", mint_session(SECRET, "shr-1", "alice", NOW0 + 100, email="a@lab.example",
                                                       basis="g"), NOW0)["groups"] == ()
    with pytest.raises(ValueError):
        mint_session(SECRET, "shr-1", "alice", NOW0 + 100, email="a@lab.example", basis="g", groups=("x" * 65,))


def test_every_session_bound_equals_max_session():
    import re

    from herdr_artifact_host.share_session import MAX_SESSION as HOST_MAX
    from herdr_engineering.control_plane.share_session import MAX_SESSION as CP_MAX
    root = Path(__file__).resolve().parents[2]
    bound_re = re.compile(r"k\\?/\(?\[A-Za-z0-9_\.-\]\{1,(\d+)\}")
    for door, limit in (("herdr_engineering/control_plane", CP_MAX), ("herdr_artifact_host", HOST_MAX)):
        for name, marker in (("share.js", "LANDING_PATH"), ("anchor.js", "SESSION_PATH")):
            text = (root / door / "share_static" / name).read_text()
            line = next(ln for ln in text.splitlines() if marker in ln and "{1," in ln)
            [bound] = bound_re.findall(line)
            assert int(bound) == limit, f"{door}/share_static/{name}"
    # The nginx edge in front of both lab doors matches the session segment too.
    for conf, limit in (("share-http.conf", CP_MAX), ("artifact-host-http.conf", HOST_MAX)):
        text = (root / "deploy/control-plane/collab-edge" / conf).read_text()
        bounds = bound_re.findall(text)
        assert len(bounds) == 2 and all(int(b) == limit for b in bounds), (conf, bounds)


def test_mint_verdict_uses_the_groups_the_session_will_carry(make_door):
    door = make_door({}, trusted=("G" * 65,))        # only trusted-looking group is too long for the session
    status, _, body = open_session(door.env, access("alice", groups=("G" * 65,)), ident("alice"))
    assert status == 403 and json.loads(body) == {"status": "awaiting_approval"}
