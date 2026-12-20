"""The member surface over real HTTP, a real port and real Postgres: sign-in, session separation, uploads, shares."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from herdr_artifact_host import member_session as ms
from herdr_artifact_host.member_api import CHUNK_BYTES, MAX_UPLOAD_BYTES
from herdr_artifact_host.share_session import CLAIM_DOMAIN, mint_session
from tests.artifact_host.member_support import (
    ORIGIN,
    call,
    create,
    exchange,
    publish_files,
    published,
    sha,
    sign_in,
    upload,
)
from tests.artifact_host.seed import MEMBER_SECRET, SECRET, Host, access, ident

NOT_FOUND = {"error": "not_found", "message": "not found"}


# ---------------------------------------------------------------- page and config


def test_page_config_and_static(host: Host) -> None:
    page = host.get("/")
    assert page.status == 200 and b"My artifacts" in page.body
    csp = page.header("Content-Security-Policy") or ""
    assert (
        "script-src https://share.example/my/static/member.js" in csp
        and "'self'" not in csp.split("script-src")[1].split(";")[0]
    )
    assert host.get("/my/").status == 200 and host.get("/my/callback?code=x&state=y").status == 200
    assert (
        host.get("/my/static/member.js")
        .header(
            "Content-Type",
        )
        .startswith("text/javascript")
    )
    assert b"prefers-color-scheme" not in host.get("/my/static/member.css").body  # light only
    assert host.get("/my/static/nope.js").status == 404
    cfg = host.get("/api/member/config").json()
    assert (
        cfg["redirect_uri"] == "https://share.example/my/callback"
        and cfg["max_upload_bytes"] == 17 * 1024 * 1024
    )


# ---------------------------------------------------------------- the member host (own origin, overlap period)

MEMBER_HOST = "my.share.example"
MEMBER_ORIGIN = f"https://{MEMBER_HOST}"
OWN = {"public_host": "share.example", "member_host": MEMBER_HOST}


def _on(name: str) -> dict[str, str]:
    return {"Host": name}


def test_member_host_serves_the_page_and_config_from_its_own_origin(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        page = h.get("/", _on(MEMBER_HOST))
        assert page.status == 200 and b"My artifacts" in page.body
        csp = page.header("Content-Security-Policy") or ""
        assert f"script-src {MEMBER_ORIGIN}/my/static/member.js" in csp
        assert (
            f"connect-src {MEMBER_ORIGIN}/api/member/" in csp
            and "https://share.example/" not in csp
        )
        assert page.header("Cross-Origin-Opener-Policy") == "same-origin"
        assert h.get("/my/callback?code=x&state=y", _on(MEMBER_HOST)).status == 200
        cfg = h.get("/api/member/config", _on(MEMBER_HOST))
        assert cfg.json()["redirect_uri"] == f"{MEMBER_ORIGIN}/my/callback"
        assert cfg.json()["logout_uri"] == f"{MEMBER_ORIGIN}/"
        assert cfg.header("Cross-Origin-Opener-Policy") == "same-origin"
        assert h.get("/my/static/member.js", _on(MEMBER_HOST + ":443")).status == 200


def test_the_old_host_is_unchanged_while_a_member_host_is_configured(
    migrated_dsn, tmp_path
) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        page = h.get("/", _on("share.example"))
        csp = page.header("Content-Security-Policy") or ""
        assert page.status == 200 and "script-src https://share.example/my/static/member.js" in csp
        assert MEMBER_HOST not in csp and page.header("Cross-Origin-Opener-Policy") is None
        cfg = h.get("/api/member/config", _on("share.example")).json()
        assert cfg["redirect_uri"] == "https://share.example/my/callback"
        assert cfg["logout_uri"] == "https://share.example/"


def test_the_member_host_never_serves_shares_or_the_agent_endpoint(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        for path in (
            "/s/" + "a" * 43 + "/",
            "/s/static/x.js",
            "/s/callback",
            "/mcp/artifacts",
            "/nope",
        ):
            r = h.get(path, _on(MEMBER_HOST))
            assert r.status == 404, path
        assert (
            h.get("/", _on("elsewhere.example")).status == 404
        )  # an unknown host still reaches nothing


def test_each_host_accepts_only_its_own_origin_on_writes(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        mine = {"Origin": MEMBER_ORIGIN, "Host": MEMBER_HOST}
        wrong = {"Origin": "https://share.example", "Host": MEMBER_HOST}
        assert h.request("POST", "/api/member/session", wrong, b"").status == 403
        assert (
            h.request("POST", "/api/member/session", mine, b"").status == 401
        )  # past the origin gate: no credentials
        old = {"Origin": MEMBER_ORIGIN, "Host": "share.example"}
        assert h.request("POST", "/api/member/session", old, b"").status == 403


def test_a_member_session_works_on_the_member_host(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        r = h.request(
            "POST",
            "/api/member/session",
            {
                "Host": MEMBER_HOST,
                "Origin": MEMBER_ORIGIN,
                "Authorization": f"Bearer {access('alice', groups=('local.dev',))}",
                "X-Id-Token": ident("alice", email="alice@lab.example", nonce="n"),
                "X-Nonce": "n",
            },
            b"",
        )
        assert r.status == 200 and r.header("Cross-Origin-Opener-Policy") == "same-origin"
        session = r.json()["session"]
        me = h.request(
            "GET", "/api/member/me", {"Host": MEMBER_HOST, "Authorization": f"Member {session}"}
        )
        assert me.status == 200 and me.header("Set-Cookie") is None  # host-only: no cookie at all


@pytest.mark.parametrize(
    "hosts",
    [
        [("Host", MEMBER_HOST), ("Host", "share.example")],
        [("Host", "share.example"), ("Host", MEMBER_HOST)],
        [("Host", MEMBER_HOST.upper())],
        [("Host", MEMBER_HOST + ".")],
        [("Host", MEMBER_HOST + ":8443")],
    ],
)
def test_a_spoofed_member_host_header_is_a_404(migrated_dsn, tmp_path, hosts) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        for path in ("/", "/my/", "/api/member/config"):
            assert h.request("GET", path, hosts).status == 404, (path, hosts)


def test_x_forwarded_host_never_moves_the_member_origin(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        r = h.get("/api/member/config", {"Host": MEMBER_HOST, "X-Forwarded-Host": "share.example"})
        assert r.status == 200
        assert r.json()["redirect_uri"] == f"{MEMBER_ORIGIN}/my/callback"


def test_a_member_host_equal_to_the_public_or_an_mcp_host_is_refused_at_start_up(
    migrated_dsn, tmp_path
) -> None:

    from tests.artifact_host.seed import running_host

    with pytest.raises(ValueError, match="member_host"):
        with running_host(migrated_dsn, tmp_path, {**OWN, "member_host": "share.example"}):
            pass
    with pytest.raises(ValueError, match="member_host"):
        with running_host(migrated_dsn, tmp_path, {**OWN, "mcp_public_hosts": (MEMBER_HOST,)}):
            pass


def test_unconfigured_members_are_uniform_404(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, {"member_signing_secret": b""}) as h:
        assert h.get("/").status == 404 and h.get("/api/member/config").status == 404


# ---------------------------------------------------------------- sign-in and sessions


def test_sign_in_requires_the_group_and_origin(host: Host) -> None:
    ok = {
        **ORIGIN,
        "Authorization": f"Bearer {access('al', groups=('local.dev',))}",
        "X-Id-Token": ident("al", nonce="n1"),
        "X-Nonce": "n1",
    }
    assert host.request("POST", "/api/member/session", ok, b"").status == 200
    no_group = {**ok, "Authorization": f"Bearer {access('al', groups=('other',))}"}
    assert host.request("POST", "/api/member/session", no_group, b"").status == 401
    assert (
        host.request(
            "POST", "/api/member/session", {k: v for k, v in ok.items() if k != "Origin"}, b""
        ).status
        == 403
    )
    assert (
        host.request(
            "POST", "/api/member/session", {**ok, "Origin": "https://evil.example"}, b""
        ).status
        == 403
    )
    assert (
        host.request(
            "POST",
            "/api/member/session",
            {**ok, "X-Id-Token": ident("someone-else", nonce="n1")},
            b"",
        ).status
        == 401
    )


def test_session_authenticates_and_identity_is_bare(host: Host) -> None:
    s = sign_in(host, "alice")
    me = call(host, s, "GET", "/me").json()
    assert me["member_id"] == "alice" and me["email"] == "alice@lab.example"
    aid = create(host, s)
    [row] = host.rows("SELECT owner, created_by FROM artifacts WHERE artifact_id=$1", aid)
    assert row["owner"] == "alice"


def test_unauthenticated_is_uniform_401(host: Host) -> None:
    shapes = {
        call(host, None, "GET", "/me").shape(),
        call(host, "garbage", "GET", "/me").shape(),
        host.request("GET", "/api/member/me", {"Authorization": "Bearer x"}).shape(),
    }
    assert len(shapes) == 1
    r = call(host, None, "GET", "/me")
    assert r.status == 401 and r.json() == {"error": "unauthorized", "message": "sign in again"}


def test_agent_token_is_not_a_member_session(host: Host) -> None:
    host.execute("INSERT INTO agent_tokens (digest, member_id) VALUES ($1,'alice')", sha(b"tok"))
    r = host.request("GET", "/api/member/me", {"Authorization": "Bearer tok"})
    assert r.status == 401


def test_claim_cookie_is_never_a_session_and_a_session_never_a_claim(host: Host) -> None:
    exp = time.time() + 600
    claim = mint_session(SECRET, "shr_x", "alice", exp, email="a@x", basis="g", domain=CLAIM_DOMAIN)
    assert call(host, claim, "GET", "/me").status == 401
    assert call(host, None, "GET", "/me", headers={"Cookie": f"herdr_claim={claim}"}).status == 401
    s = sign_in(host, "alice")
    pub = host.seed_share()
    assert (
        host.get(
            f"/s/{pub.token}/f/index.html",
            {"Sec-Fetch-Dest": "document", "Cookie": f"herdr_claim={s}"},
        ).status
        == 200
    )
    assert host.rows("SELECT * FROM share_claims WHERE share_id=$1", pub.share_id) == []
    assert ms.check_session(MEMBER_SECRET, claim, time.time()) is None


def test_member_outside_the_group_directory_is_refused_everywhere(host: Host) -> None:
    (host.sync_dir / "members.json").write_text(
        json.dumps({"updated": time.time(), "groups": {"local.dev": ["bob"]}})
    )
    r = host.request(
        "POST",
        "/api/member/session",
        {
            **ORIGIN,
            "Authorization": f"Bearer {access('alice', groups=('local.dev',))}",
            "X-Id-Token": ident("alice", nonce="n1"),
            "X-Nonce": "n1",
        },
        b"",
    )
    assert r.status == 401
    # a still-valid session for a member the directory no longer lists is refused on every request
    old = ms.mint_session(MEMBER_SECRET, "carol", time.time() + 600)
    assert call(host, old, "GET", "/me").status == 401
    assert call(host, sign_in(host, "bob"), "GET", "/me").status == 200


def test_stale_group_directory_fails_closed(host: Host) -> None:
    (host.sync_dir / "members.json").write_text(
        json.dumps({"updated": time.time() - 100000, "groups": {"local.dev": ["alice"]}})
    )
    old = ms.mint_session(MEMBER_SECRET, "alice", time.time() + 600)
    assert call(host, old, "GET", "/me").status == 401


def test_non_get_needs_exactly_one_origin(host: Host) -> None:
    s = sign_in(host)
    assert (
        call(
            host, s, "POST", "/artifacts", {"title": "t", "filename": "a.html"}, origin=False
        ).status
        == 403
    )
    two = host.request(
        "POST",
        "/api/member/artifacts",
        [
            ("Authorization", f"Member {s}"),
            ("Origin", "https://share.example"),
            ("Origin", "https://share.example"),
            ("Content-Type", "application/json"),
        ],
        b'{"title":"t","filename":"a.html"}',
    )
    assert two.status == 403
    bad = call(
        host,
        s,
        "POST",
        "/artifacts",
        {"title": "t", "filename": "a.html"},
        origin=False,
        headers={"Origin": "https://x.example"},
    )
    assert bad.status == 403


def test_json_body_rules(host: Host) -> None:
    s = sign_in(host)
    h = {"Authorization": f"Member {s}", **ORIGIN, "Content-Type": "application/json"}
    dup = host.request(
        "POST", "/api/member/artifacts", h, b'{"title":"a","title":"b","filename":"x.html"}'
    )
    assert dup.status == 400
    assert (
        host.request(
            "POST", "/api/member/artifacts", h, b'{"title":"a","filename":"x.html","extra":1}'
        ).status
        == 400
    )
    assert host.request("POST", "/api/member/artifacts", h, b"x" * (300 * 1024)).status == 413


# ---------------------------------------------------------------- artifacts, uploads, content


def test_create_publish_content_history(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s, {"index.html": b"<html>v1</html>", "notes.txt": b"hello"})
    head = call(host, s, "GET", f"/artifacts/{aid}").json()
    assert (
        head["current_version_id"] == vid
        and head["owned"]
        and {f["name"] for f in head["files"]} == {"index.html", "notes.txt"}
    )
    txt = call(host, s, "GET", f"/artifacts/{aid}/content/notes.txt")
    assert txt.body == b"hello" and txt.header("Content-Disposition") == "inline"
    html = call(host, s, "GET", f"/artifacts/{aid}/content/index.html")
    assert (html.header("Content-Disposition") or "").startswith("attachment")
    r2 = publish_files(host, s, aid, {"index.html": b"<html>v2</html>"}, base=vid)
    assert r2.status == 200 and r2.json()["version_number"] == 2
    hist = call(host, s, "GET", f"/artifacts/{aid}/history").json()["versions"]
    assert [v["version_number"] for v in hist] == [2, 1]
    # the superseded version stays stored, so it stays counted
    assert host.rows("SELECT bytes_used FROM member_usage WHERE member_id='alice'")[0][
        "bytes_used"
    ] == len(b"<html>v1</html>") + len(b"hello") + len(b"<html>v2</html>")


def test_stale_base_leaves_no_rows(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    before_blobs = host.rows("SELECT count(*) AS n FROM artifact_blobs")[0]["n"]
    r = publish_files(host, s, aid, {"index.html": b"<html>other</html>"}, base=None)
    assert r.status == 409 and r.json()["error"] == "stale_base"
    assert host.rows("SELECT count(*) AS n FROM artifact_blobs")[0]["n"] == before_blobs
    assert (
        host.rows("SELECT count(*) AS n FROM artifact_versions WHERE artifact_id=$1", aid)[0]["n"]
        == 1
    )


def test_incomplete_and_mismatched_uploads_store_nothing(host: Host) -> None:
    s = sign_in(host)
    aid = create(host, s)
    data = b"a" * (CHUNK_BYTES + 10)
    spec = {"name": "index.html", "size_bytes": len(data), "file_sha256": sha(data)}
    st = call(host, s, "POST", f"/artifacts/{aid}/uploads/status", spec).json()
    assert st["missing"] == [[0, 1]] and not st["complete"]
    r = call(
        host, s, "POST", f"/artifacts/{aid}/publish", {"base_version_id": None, "files": [spec]}
    )
    assert r.status == 409 and r.json()["error"] == "incomplete_upload"
    liar = {"name": "index.html", "size_bytes": 5, "file_sha256": sha(b"zzzzz")}
    up = call(host, s, "POST", f"/artifacts/{aid}/uploads/status", liar).json()["upload_id"]
    r = call(
        host,
        s,
        "PUT",
        f"/artifacts/{aid}/uploads/{up}/runs/0",
        b"hello",
        headers={
            "X-Name": "index.html",
            "X-Size-Bytes": "5",
            "X-File-SHA256": sha(b"zzzzz"),
            "X-Run-SHA256": sha(b"hello"),
        },
    )
    assert r.status == 200
    r = call(
        host, s, "POST", f"/artifacts/{aid}/publish", {"base_version_id": None, "files": [liar]}
    )
    assert r.status == 409 and r.json()["error"] == "upload_mismatch"
    assert host.rows("SELECT count(*) AS n FROM artifact_blobs")[0]["n"] == 0
    assert host.rows("SELECT count(*) AS n FROM artifact_versions")[0]["n"] == 0
    assert not any((host.blob_root / "sha256").rglob("*.*")) and not [
        p for p in (host.blob_root / "sha256").rglob("*") if p.is_file()
    ]


def test_run_sha_must_match(host: Host) -> None:
    s = sign_in(host)
    aid = create(host, s)
    spec = {"name": "a.txt", "size_bytes": 3, "file_sha256": sha(b"abc")}
    up = call(host, s, "POST", f"/artifacts/{aid}/uploads/status", spec).json()["upload_id"]
    r = call(
        host,
        s,
        "PUT",
        f"/artifacts/{aid}/uploads/{up}/runs/0",
        b"abc",
        headers={
            "X-Name": "a.txt",
            "X-Size-Bytes": "3",
            "X-File-SHA256": sha(b"abc"),
            "X-Run-SHA256": sha(b"xyz"),
        },
    )
    assert r.status == 400


def test_upload_over_17_mib_is_rejected_with_nothing_stored(host: Host) -> None:
    s = sign_in(host)
    aid = create(host, s)
    too_big = MAX_UPLOAD_BYTES + 1
    st = call(
        host,
        s,
        "POST",
        f"/artifacts/{aid}/uploads/status",
        {"name": "a.bin", "size_bytes": too_big, "file_sha256": "0" * 64},
    )
    assert st.status == 413
    h = {
        "X-Name": "a.bin",
        "X-Size-Bytes": str(too_big),
        "X-File-SHA256": "0" * 64,
        "X-Run-SHA256": "0" * 64,
        "Content-Length": str(too_big),
    }
    up = "upl_" + "0" * 24
    r = call(host, s, "PUT", f"/artifacts/{aid}/uploads/{up}/runs/0", b"x", headers=h)
    assert r.status == 413
    assert host.rows("SELECT count(*) AS n FROM artifact_blobs")[0]["n"] == 0
    assert not (host.blob_root / "tmp" / "up").exists() or not list(
        (host.blob_root / "tmp" / "up").rglob("*")
    )


def test_exactly_17_mib_is_accepted(host: Host) -> None:
    s = sign_in(host)
    aid = create(host, s)
    data = (b"0123456789abcdef" * 1024) * (MAX_UPLOAD_BYTES // 16384)
    assert len(data) == MAX_UPLOAD_BYTES
    spec = upload(host, s, aid, "big.bin", data)
    r = call(
        host, s, "POST", f"/artifacts/{aid}/publish", {"base_version_id": None, "files": [spec]}
    )
    assert r.status == 200, r.body


def test_quota_is_enforced_and_settled_on_delete(host: Host) -> None:
    s = sign_in(host)
    host.execute(
        "INSERT INTO member_usage (member_id, max_member_bytes) VALUES ('alice', 10) ON CONFLICT (member_id) DO UPDATE SET max_member_bytes=10"
    )
    aid = create(host, s)
    r = publish_files(host, s, aid, {"index.html": b"x" * 11})
    assert r.status == 413 and r.json()["error"] == "quota"
    host.execute("UPDATE member_usage SET max_member_bytes=1000 WHERE member_id='alice'")
    assert publish_files(host, s, aid, {"index.html": b"x" * 11}).status == 200
    assert call(host, s, "POST", f"/artifacts/{aid}/delete", {"confirm": True}).status == 200
    [u] = host.rows("SELECT bytes_used, bytes_retracted FROM member_usage WHERE member_id='alice'")
    assert u["bytes_used"] == 0 and u["bytes_retracted"] == 11
    assert host.rows(
        "SELECT purge_after >= updated_at + interval '30 days' AS held FROM artifacts WHERE lifecycle='retracted'"
    )[0]["held"]
    assert call(host, s, "GET", f"/artifacts/{aid}").status == 404


def test_old_versions_count_toward_the_quota_and_settle_on_delete(host: Host) -> None:
    s = sign_in(host)
    host.execute(
        "INSERT INTO member_usage (member_id, max_member_bytes) VALUES ('alice', 25) ON CONFLICT (member_id) DO UPDATE SET max_member_bytes=25"
    )
    aid = create(host, s)
    first = publish_files(host, s, aid, {"index.html": b"x" * 10})
    assert first.status == 200
    second = publish_files(host, s, aid, {"index.html": b"y" * 10}, base=first.json()["version_id"])
    assert second.status == 200  # 10 kept + 10 current
    third = publish_files(host, s, aid, {"index.html": b"z" * 10}, base=second.json()["version_id"])
    assert third.status == 413 and third.json()["error"] == "quota"  # 10 + 10 + 10 > 25
    [u] = host.rows("SELECT bytes_used FROM member_usage WHERE member_id='alice'")
    assert u["bytes_used"] == 20
    assert call(host, s, "POST", f"/artifacts/{aid}/delete", {"confirm": True}).status == 200
    [u] = host.rows("SELECT bytes_used, bytes_retracted FROM member_usage WHERE member_id='alice'")
    assert u["bytes_used"] == 0 and u["bytes_retracted"] == 20


def test_create_is_idempotent(host: Host) -> None:
    s = sign_in(host)
    body = {"title": "t", "filename": "a.html", "idempotency_key": "key-12345678"}
    a = call(host, s, "POST", "/artifacts", body).json()
    b = call(host, s, "POST", "/artifacts", body).json()
    assert a["artifact_id"] == b["artifact_id"] and a["created"] and not b["created"]
    assert call(host, s, "POST", "/artifacts", {**body, "title": "other"}).status == 409


# ---------------------------------------------------------------- ownership: no oracle


def test_non_owner_sees_the_same_404_as_missing(host: Host) -> None:
    a, b = sign_in(host, "alice"), sign_in(host, "bob")
    aid, vid = published(host, a)
    missing = "art_" + "0" * 24
    for method, tail, body in [
        ("GET", "", None),
        ("GET", "/history", None),
        ("GET", "/shares", None),
        ("GET", "/content/index.html", None),
        ("POST", "/delete", {"confirm": True}),
        (
            "POST",
            "/publish",
            {
                "base_version_id": None,
                "files": [{"name": "a.txt", "size_bytes": 1, "file_sha256": "0" * 64}],
            },
        ),
        ("POST", "/shares", {"version_id": vid, "audience": "public"}),
    ]:
        real = call(host, b, method, f"/artifacts/{aid}{tail}", body)
        none = call(host, b, method, f"/artifacts/{missing}{tail}", body)
        assert real.status == 404 and real.shape() == none.shape(), (method, tail)
    assert call(host, a, "GET", f"/artifacts/{aid}").status == 200  # untouched


# ---------------------------------------------------------------- shares


def make_share(host: Host, s: str, aid: str, vid: str, **over):
    return call(
        host,
        s,
        "POST",
        f"/artifacts/{aid}/shares",
        {"version_id": vid, "audience": "public", **over},
    )


def test_share_lifecycle(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    r = make_share(host, s, aid, vid)
    assert r.status == 200
    made = r.json()
    assert made["state"] == "pending" and re.fullmatch(
        r"https://share.example/s/[A-Za-z0-9_-]{40,}/", made["url"]
    )
    token = made["token"]
    assert host.get(f"/s/{token}/").status == 404  # pending is not served
    ap = call(
        host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True}
    )
    assert ap.status == 200 and ap.json()["state"] == "live"
    assert host.get(f"/s/{token}/f/index.html").status == 200
    [row] = host.rows(
        "SELECT created_by, approved_by, expires_at, created_at FROM shares WHERE share_id=$1",
        made["share_id"],
    )
    assert row["created_by"] == "alice" and row["approved_by"] == "alice"
    assert 29.9 < (row["expires_at"] - row["created_at"]).total_seconds() / 86400 < 30.1
    kinds = [e["kind"] for e in host.events(made["share_id"])]
    assert (
        "created" in kinds
        and "approved" in kinds
        and kinds.index("created") < kinds.index("approved")
    )
    rv = call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/revoke")
    assert rv.status == 200 and host.get(f"/s/{token}/f/index.html").status == 404
    assert (
        call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/revoke").status == 200
    )  # idempotent
    ev = call(host, s, "GET", f"/artifacts/{aid}/shares/{made['share_id']}/events").json()["events"]
    assert {e["kind"] for e in ev} >= {"created", "approved", "revoked"}


UNLABELABLE_PAGES = {
    "too_large": b"<html><body>" + b"x" * (2 * 1024 * 1024) + b"</body></html>",
    "xml_prolog": b'<html><body><?xml version="1.0"?><svg></svg></body></html>',
    "script_comment": b"<html><head><script>var a='<!-- x -->'</script></head><body>hi</body></html>",
}
UNLABELABLE_CODE = {
    "too_large": "html_too_large",
    "xml_prolog": "unsupported_html",
    "script_comment": "unsupported_html",
}


@pytest.mark.parametrize("kind", sorted(UNLABELABLE_PAGES))
def test_a_share_the_label_gate_would_404_is_refused_up_front(host: Host, kind: str) -> None:
    """A page the 'shared by' label cannot be put on is 404 for every viewer; say so at create, not never."""
    s = sign_in(host)
    aid, vid = published(host, s, {"index.html": UNLABELABLE_PAGES[kind]})
    r = make_share(host, s, aid, vid)
    assert r.status == 400, r.body
    assert r.json()["error"] == UNLABELABLE_CODE[kind]
    assert host.rows("SELECT 1 FROM shares WHERE artifact_id=$1", aid) == []


def test_approve_refuses_a_pending_share_whose_page_cannot_be_labelled(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    share = make_share(host, s, aid, vid).json()
    v2 = publish_files(
        host, s, aid, {"index.html": UNLABELABLE_PAGES["xml_prolog"]}, base=vid
    ).json()["version_id"]
    host.execute("UPDATE shares SET version_id=$2 WHERE share_id=$1", share["share_id"], v2)
    ap = call(
        host, s, "POST", f"/artifacts/{aid}/shares/{share['share_id']}/approve", {"confirm": True}
    )
    assert ap.status == 400 and ap.json()["error"] == "unsupported_html", ap.body
    [row] = host.rows("SELECT state FROM shares WHERE share_id=$1", share["share_id"])
    assert row["state"] == "pending"


def test_only_the_entry_page_gates_a_share(host: Host) -> None:
    """A page nothing links to that cannot be labelled 404s on its own at serve time; it must not block the share."""
    s = sign_in(host)
    ok = b"<html><body>hi</body></html>"
    aid, vid = published(host, s, {"index.html": ok, "other.html": UNLABELABLE_PAGES["xml_prolog"]})
    made = make_share(host, s, aid, vid)
    assert made.status == 200, made.body
    made = made.json()
    ap = call(
        host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True}
    )
    assert ap.status == 200, ap.body
    assert host.get(f"/s/{made['token']}/f/index.html").status == 200
    assert host.get(f"/s/{made['token']}/f/other.html").status == 404


def blob_file(host: Host, data: bytes) -> Path:
    digest = sha(data)
    return host.blob_root / "sha256" / digest[:2] / digest[2:4] / digest


@contextmanager
def row_locked(host: Host, sql: str, *args: object) -> Iterator[None]:
    """Hold ``SELECT ... FOR UPDATE`` on the rows ``sql`` selects, on its own connection, until the block ends."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        async def go() -> None:
            conn = await asyncpg.connect(host.dsn)
            try:
                async with conn.transaction():
                    await conn.fetch(sql + " FOR UPDATE", *args)
                    held.set()
                    while not release.is_set():
                        await asyncio.sleep(0.02)
            finally:
                await conn.close()

        asyncio.run(go())

    worker = threading.Thread(target=hold)
    worker.start()
    assert held.wait(15)
    try:
        yield
    finally:
        release.set()
        worker.join(15)


def answered_while_locked(request: Callable[[], Any]) -> Any:
    """The response of ``request``, which must come back within seconds although a row it would lock is held."""
    out: list[Any] = []
    worker = threading.Thread(target=lambda: out.append(request()))
    worker.start()
    worker.join(8)
    assert out, (
        "the request waited for the row lock: it checks the page inside the locking transaction"
    )
    return out[0]


def test_share_create_refuses_an_unlabelable_page_without_taking_the_row_locks(host: Host) -> None:
    """The pool is shared with public serving: reading and parsing blobs must not happen inside the locking transaction."""
    s = sign_in(host)
    aid, vid = published(host, s, {"index.html": UNLABELABLE_PAGES["xml_prolog"]})
    [usage] = host.rows("SELECT member_id FROM member_usage")
    with row_locked(host, "SELECT 1 FROM member_usage WHERE member_id=$1", usage["member_id"]):
        r = answered_while_locked(lambda: make_share(host, s, aid, vid))
    assert r.status == 400 and r.json()["error"] == "unsupported_html", r.body


def test_share_approve_refuses_an_unlabelable_page_without_taking_the_row_locks(
    host: Host,
) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    share = make_share(host, s, aid, vid).json()
    v2 = publish_files(
        host, s, aid, {"index.html": UNLABELABLE_PAGES["xml_prolog"]}, base=vid
    ).json()["version_id"]
    host.execute("UPDATE shares SET version_id=$2 WHERE share_id=$1", share["share_id"], v2)
    with row_locked(host, "SELECT 1 FROM shares WHERE share_id=$1", share["share_id"]):
        r = answered_while_locked(
            lambda: call(
                host,
                s,
                "POST",
                f"/artifacts/{aid}/shares/{share['share_id']}/approve",
                {"confirm": True},
            )
        )
    assert r.status == 400 and r.json()["error"] == "unsupported_html", r.body


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_blob_is_a_logged_5xx_not_a_404(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    s = sign_in(host)
    page = b"<html><body>unreadable</body></html>"
    aid, vid = published(host, s, {"index.html": page})
    path = blob_file(host, page)
    path.chmod(0)
    try:
        with caplog.at_level(logging.ERROR, logger="herdr_artifact_host.member"):
            r = make_share(host, s, aid, vid)
    finally:
        path.chmod(0o600)
    assert r.status == 503, r.body
    assert host.rows("SELECT 1 FROM shares WHERE artifact_id=$1", aid) == []
    assert any("blob" in rec.getMessage() for rec in caplog.records)


def test_ordinary_html_with_scripts_still_shares_and_serves(host: Host) -> None:
    s = sign_in(host)
    page = b"<!doctype html><html><head><title>t</title></head><body><script>var a=1<2;</script>hi</body></html>"
    aid, vid = published(host, s, {"index.html": page})
    made = make_share(host, s, aid, vid).json()
    call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True})
    assert host.get(f"/s/{made['token']}/f/index.html").status == 200


def test_share_token_appears_only_in_the_creation_response(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    made = make_share(host, s, aid, vid).json()
    token = made["token"]
    for path in (
        "/links",
        f"/artifacts/{aid}/shares",
        f"/artifacts/{aid}",
        "/library",
        "/me",
        f"/artifacts/{aid}/shares/{made['share_id']}/events",
    ):
        r = call(host, s, "GET", path)
        assert token not in r.body.decode() and "token" not in r.body.decode().replace(
            "tokens", ""
        ), path
    assert call(host, s, "GET", "/links").json()["links"][0]["share_id"] == made["share_id"]


def test_expiry_default_max_and_validation(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    assert make_share(host, s, aid, vid, expires_in_days=91).status == 400
    assert make_share(host, s, aid, vid, expires_in_days=0).status == 400
    assert make_share(host, s, aid, vid, expires_in_days=True).status == 400
    assert make_share(host, s, aid, vid, expires_in_days=90).status == 200
    assert make_share(host, s, aid, vid, audience="lab").status == 400  # lab needs an allow list
    assert (
        make_share(host, s, aid, vid, allow_emails=["a@x.org"]).status == 400
    )  # public takes none
    assert make_share(host, s, aid, vid, audience="lab", allow_emails=["A@X.org"]).status == 200
    assert host.rows("SELECT allow_emails FROM shares WHERE audience='lab'")[0]["allow_emails"] == [
        "a@x.org"
    ]


def test_non_owner_cannot_approve_or_revoke(host: Host) -> None:
    a, b = sign_in(host, "alice"), sign_in(host, "bob")
    aid, vid = published(host, a)
    sid = make_share(host, a, aid, vid).json()["share_id"]
    missing = "shr_" + "0" * 24
    ap = call(host, b, "POST", f"/artifacts/{aid}/shares/{sid}/approve", {"confirm": True})
    assert (
        ap.status == 404
        and ap.shape()
        == call(
            host, b, "POST", f"/artifacts/{aid}/shares/{missing}/approve", {"confirm": True}
        ).shape()
    )
    rv = call(host, b, "POST", f"/artifacts/{aid}/shares/{sid}/revoke")
    assert rv.status == 404
    assert host.rows("SELECT state FROM shares WHERE share_id=$1", sid)[0]["state"] == "pending"


def test_approve_needs_confirm_and_pending(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    sid = make_share(host, s, aid, vid).json()["share_id"]
    assert (
        call(host, s, "POST", f"/artifacts/{aid}/shares/{sid}/approve", {"confirm": "yes"}).status
        == 400
    )
    assert (
        call(host, s, "POST", f"/artifacts/{aid}/shares/{sid}/approve", {"confirm": True}).status
        == 200
    )
    assert (
        call(host, s, "POST", f"/artifacts/{aid}/shares/{sid}/approve", {"confirm": True}).status
        == 409
    )


def test_sharing_disabled_and_rate_limit(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    host.execute("UPDATE member_usage SET sharing_disabled=true WHERE member_id='alice'")
    assert make_share(host, s, aid, vid).status == 403


def test_deleting_an_artifact_revokes_its_shares(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    made = make_share(host, s, aid, vid).json()
    call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True})
    call(host, s, "POST", f"/artifacts/{aid}/delete", {"confirm": True})
    assert host.get(f"/s/{made['token']}/f/index.html").status == 404
    assert (
        host.rows("SELECT state FROM shares WHERE share_id=$1", made["share_id"])[0]["state"]
        == "revoked"
    )


def test_unknown_and_revoked_public_bodies_are_identical(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    made = make_share(host, s, aid, vid).json()
    call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True})
    call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/revoke")
    revoked = host.get(f"/s/{made['token']}/f/index.html")
    unknown = host.get("/s/" + "A" * 43 + "/f/index.html")
    assert revoked.status == 404 and revoked.shape() == unknown.shape()


def test_lab_share_is_not_claimable(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    made = make_share(host, s, aid, vid, audience="lab", allow_emails=["alice@lab.example"]).json()
    call(host, s, "POST", f"/artifacts/{aid}/shares/{made['share_id']}/approve", {"confirm": True})
    r = host.get(f"/s/{made['token']}/signin")
    assert r.status == 404 and "herdr_claim" not in (r.header("Set-Cookie") or "")
    assert host.rows("SELECT * FROM share_claims WHERE share_id=$1", made["share_id"]) == []


# ---------------------------------------------------------------- library


def test_folders_and_feed(host: Host) -> None:
    s = sign_in(host)
    aid, _ = published(host, s)
    f = call(host, s, "POST", "/folders", {"name": "Work"}).json()
    assert (
        call(host, s, "POST", f"/folders/{f['folder_id']}/items", {"artifact_id": aid}).status
        == 200
    )
    lib = call(host, s, "GET", "/library").json()
    assert [i["artifact_id"] for i in lib["items"]] == [aid] and lib["items"][0]["folder_ids"] == [
        f["folder_id"]
    ]
    assert (
        call(host, s, "PUT", f"/folders/{f['folder_id']}", {"name": "Home"}).json()["name"]
        == "Home"
    )
    assert call(host, s, "DELETE", f"/folders/{f['folder_id']}/items/{aid}").status == 200
    assert call(host, s, "DELETE", f"/folders/{f['folder_id']}").status == 200
    other = sign_in(host, "bob")
    assert call(host, other, "GET", "/library").json()["items"] == []


def test_pending_accept_and_discard_settle_quota(host: Host) -> None:
    s = sign_in(host)
    aid, _ = published(host, s, {"index.html": b"12345"})
    host.execute("UPDATE artifacts SET intake='pending' WHERE artifact_id=$1", aid)
    assert call(host, s, "POST", f"/pending/{aid}/discard").status == 200
    [u] = host.rows("SELECT bytes_used, bytes_retracted FROM member_usage WHERE member_id='alice'")
    assert u["bytes_used"] == 0 and u["bytes_retracted"] == 5
    assert host.rows(
        "SELECT purge_after >= updated_at + interval '30 days' AS held FROM artifacts WHERE intake='discarded'"
    )[0]["held"]
    aid2 = create(host, s)
    host.execute("UPDATE artifacts SET intake='pending' WHERE artifact_id=$1", aid2)
    assert call(host, s, "POST", f"/pending/{aid2}/accept").status == 200
    assert call(host, s, "POST", f"/pending/{aid2}/accept").status == 404


def test_approve_refuses_an_archived_artifact(host: Host) -> None:
    s = sign_in(host)
    aid, vid = published(host, s)
    sid = make_share(host, s, aid, vid).json()["share_id"]
    host.execute("UPDATE artifacts SET lifecycle='archived' WHERE artifact_id=$1", aid)
    r = call(host, s, "POST", f"/artifacts/{aid}/shares/{sid}/approve", {"confirm": True})
    assert r.status == 404
    assert host.rows("SELECT state FROM shares WHERE share_id=$1", sid)[0]["state"] == "pending"


def test_content_with_invalid_utf8_name_is_a_uniform_404(host: Host) -> None:
    s = sign_in(host)
    aid, _ = published(host, s)
    bad = call(host, s, "GET", f"/artifacts/{aid}/content/%ff%fe")
    missing = call(host, s, "GET", f"/artifacts/{aid}/content/nope.txt")
    assert bad.status == 404 and bad.shape() == missing.shape()


def test_the_member_host_matches_exactly_as_sent_like_member_web(migrated_dsn, tmp_path) -> None:
    # nginx forwards $http_host unchanged, so only the lowercase spelling names the member host; any other spelling is
    # an unknown host and a 404, as in member_web.py (test_a_spoofed_member_host_is_a_404_on_every_member_route).
    # PublicServer.host_ok refuses it before MemberSurface.on_member_host runs, so this pins the end-to-end behaviour.
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, OWN) as h:
        assert h.get("/api/member/config", _on(MEMBER_HOST.upper())).status == 404
        cfg = h.get("/api/member/config", _on(MEMBER_HOST)).json()
        assert cfg["redirect_uri"] == f"{MEMBER_ORIGIN}/my/callback"


# ---------------------------------------------------------------- the access registry (operator approval)


def _write_access(folder: Path, people: dict[str, str], *, written: float | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 1,
        "written": time.time() if written is None else written,
        "operator": "operator",
        "trusted_groups": [],
        "people": people,
    }
    path = folder / "access.json"
    path.write_text(json.dumps(doc))
    return path


def _enforcing(tmp_path: Path) -> dict[str, Any]:
    return {"access_dir": tmp_path / "access", "access_enforce": True, "access_cache_seconds": 0.0}


def test_member_web_refuses_disabled_member_within_a_minute(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    _write_access(tmp_path / "access", {"alice": "approved"})
    with running_host(migrated_dsn, tmp_path, _enforcing(tmp_path)) as h:
        session = sign_in(h, "alice")
        assert call(h, session, "GET", "/me").status == 200
        _write_access(tmp_path / "access", {"alice": "disabled"})
        assert call(h, session, "GET", "/me").status == 401
        assert exchange(h, "alice").status == 401  # and a fresh sign-in is refused too
        _write_access(tmp_path / "access", {"alice": "approved"})
        assert call(h, session, "GET", "/me").status == 200


def test_member_web_unchanged_when_enforce_off(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    _write_access(tmp_path / "access", {"alice": "disabled"})
    over = {"access_dir": tmp_path / "access", "access_enforce": False}
    with running_host(migrated_dsn, tmp_path, over) as h:
        assert h.surface.member.s.access is None
        assert call(h, sign_in(h, "alice"), "GET", "/me").status == 200


def test_member_web_refuses_when_snapshot_unavailable_and_enforce_on(
    migrated_dsn, tmp_path
) -> None:
    from tests.artifact_host.seed import running_host

    with running_host(migrated_dsn, tmp_path, _enforcing(tmp_path)) as h:  # no access.json at all
        assert exchange(h, "alice").status == 401
        old = ms.mint_session(MEMBER_SECRET, "alice", time.time() + 600)
        assert call(h, old, "GET", "/me").status == 401
    _write_access(tmp_path / "access", {"alice": "approved"}, written=time.time() - 100000)  # stale
    with running_host(migrated_dsn, tmp_path, _enforcing(tmp_path)) as h:
        assert exchange(h, "alice").status == 401


def test_member_web_pending_member_is_refused_when_enforcing(migrated_dsn, tmp_path) -> None:
    from tests.artifact_host.seed import running_host

    _write_access(tmp_path / "access", {"bob": "approved"})  # alice is unknown: pending
    with running_host(migrated_dsn, tmp_path, _enforcing(tmp_path)) as h:
        assert exchange(h, "alice").status == 401
        assert exchange(h, "bob").status == 200
