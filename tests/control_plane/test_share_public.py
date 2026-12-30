"""The database-free public share server: real sockets, frozen tmp bundles, the uniform 404, Range, headers, events."""
import hashlib
import http.client
import json
import os
import socket
import threading
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane import share_public
from herdr_engineering.control_plane.artifact_shares import ShareStore
from herdr_engineering.control_plane.share_bundle import (
    BundleLimits,
    build_bundle,
    remove_state,
    write_state,
)
from herdr_engineering.control_plane.share_public import ShareConfig, load_state, make_share_server

CSP = ("sandbox allow-scripts allow-downloads; default-src 'self'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
       "worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'none'; frame-ancestors 'none'")
EXPOSE = "Content-Range, Content-Length, Accept-Ranges, ETag"

TOKEN = "A" * 20 + "b-_" + "9" * 20
assert len(TOKEN) == 43
OTHER_TOKEN = "Z" * 43

BODY = bytes(range(256)) * 40  # 10240 bytes
FILES = {
    "index.html": b"<!doctype html><title>t</title><p>hello</p>",
    "data/table.parquet": BODY,
    "doc.pdf": b"%PDF-1.4\n%fake\n",
    "pic.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    "empty.txt": b"",
    "my file é.txt": b"spaced",
}


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat()


class Env:
    def __init__(self, tmp_path, *, audience="public", expires_in=86400.0, files=FILES, entry=None, config_extra=None,
                 state_extra=None):
        self.root = tmp_path / "shares"
        self.events = tmp_path / "events" / "events.jsonl"
        self.events.parent.mkdir()
        self.clock = [1_900_000_000.0]
        self.share_id = "shr-1"
        index = build_bundle(self.root / self.share_id,
                             [(n, _sha(b), len(b), [b]) for n, b in files.items()],
                             entry=entry, limits=BundleLimits(1 << 24, 100))
        self.token_hash = _sha(TOKEN.encode())
        self.state = {
            "share_id": self.share_id, "audience": audience, "state": "live",
            "expires_at": None if expires_in is None else _iso(self.clock[0] + expires_in),
            "allow_emails": [], "allow_groups": [], "entry": index.entry, "title": "t",
            "files": [{"name": f.name, "sha256": f.sha256, "size": f.size, "content_type": f.content_type}
                      for f in index.files]}
        self.state.update(state_extra or {})
        write_state(self.root, self.token_hash, self.state)
        self.config = ShareConfig(shares_root=self.root, events_path=self.events, **(config_extra or {}))
        self.server = make_share_server(self.config, host="127.0.0.1", port=0, now=lambda: self.clock[0])
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_accept_encoding=True)
            for k, v in (headers or {}).items():
                conn.putheader(k, v)
            conn.endheaders(body)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def raw(self, data: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(data)
            out = b""
            while True:
                try:
                    chunk = s.recv(65536)
                except (TimeoutError, ConnectionResetError):
                    break
                if not chunk:
                    break
                out += chunk
            return out

    def event_lines(self):
        if not self.events.exists():
            return []
        return self.events.read_bytes().splitlines()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def f(path):
    return "/s/%s/f/%s" % (TOKEN, path)


def _not_found(env):
    status, headers, body = env.request("GET", "/nothing-here")
    assert status == 404
    return body


# ----------------------------------------------------------------------------- basic serving

def test_public_share_serves_entry_redirect_and_files(env):
    status, headers, body = env.request("GET", "/s/%s/" % TOKEN)
    assert status == 302
    assert headers["location"] == "f/index.html"
    assert headers["access-control-allow-origin"] == "*"
    status, headers, body = env.request("GET", f("index.html"))
    assert status == 200 and body == FILES["index.html"]
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["content-length"] == str(len(FILES["index.html"]))
    status, _, body = env.request("GET", f("data/table.parquet"))
    assert status == 200 and body == BODY
    status, _, body = env.request("GET", f("my%20file%20%C3%A9.txt"))
    assert status == 200 and body == b"spaced"
    status, _, body = env.request("GET", f("index.html") + "?v=2")
    assert status == 200 and body == FILES["index.html"]
    status, headers, _ = env.request("HEAD", "/s/%s/" % TOKEN)
    assert status == 302 and headers["location"] == "f/index.html"


def test_redirect_url_encodes_the_entry(tmp_path):
    e = Env(tmp_path, files={"my report#1.html": b"<p>x</p>"})
    try:
        status, headers, _ = e.request("GET", "/s/%s/" % TOKEN)
        assert status == 302 and headers["location"] == "f/my%20report%231.html"
        status, _, body = e.request("GET", "/s/%s/%s" % (TOKEN, headers["location"]))
        assert status == 200 and body == b"<p>x</p>"
    finally:
        e.close()


# ----------------------------------------------------------------------------- the uniform 404

TRAVERSALS = [
    "../index.html", "..%2findex.html", "%2e%2e/index.html", "%2E%2E%2Findex.html", "data/../index.html",
    "data/%2e%2e/index.html", "%252e%252e/index.html", "data%2ftable.parquet", "data%2Ftable.parquet",
    "data%5ctable.parquet", "data\\table.parquet", "index.html%00", "index.html%00.png", "./index.html",
    "data//table.parquet", "/index.html", "%c0%ae%c0%ae/index.html", "%c0%afindex.html", "%ff", "%",
    "%zz", "INDEX.HTML", "Index.html", "x" * 5000, "a/" * 600, "state.json", "../by-token/%s/state.json" % ("0" * 64),
    "../../shr-1/files/index.html", "data", "data/", "", "nope.html", "index.html/", "index.html/.",
]


def test_link_without_trailing_slash_redirects_identically_for_any_token(env):
    """``/s/<token>`` (a link pasted without its slash) gets 302 to ``<token>/`` for ANY well-formed token, live or
    not, with byte-identical responses: the redirect reveals nothing about which tokens exist."""
    seen = []
    for token in (TOKEN, OTHER_TOKEN):
        for method in ("GET", "HEAD"):
            status, headers, body = env.request(method, "/s/%s?x=1" % token)
            assert status == 302 and body == b"", (token, method)
            assert headers["location"] == "%s/" % token
            assert headers["cache-control"] == "no-store" and headers["referrer-policy"] == "no-referrer"
            seen.append({k: v for k, v in headers.items() if k not in ("date", "location")})
    assert all(h == seen[0] for h in seen)
    assert len(env.event_lines()) == 0                                    # nothing about the token is recorded


def test_every_failure_is_the_same_404_body(env, tmp_path):
    reference = _not_found(env)
    assert reference
    cases = []
    cases.append(("GET", "/s/%s/f/index.html" % OTHER_TOKEN))           # unknown token
    cases.append(("GET", "/s/%s/f/index.html" % (TOKEN[:-1])))           # malformed (short)
    cases.append(("GET", "/s/%s/f/index.html" % (TOKEN + "x")))          # malformed (long)
    cases.append(("GET", "/s/%s/f/index.html" % (TOKEN[:-1] + "%41")))   # token must not be percent-decoded
    cases.append(("GET", "/s/%s/f/index.html" % (TOKEN[:-1] + "!")))
    cases.append(("POST", "/s/%s" % TOKEN))                               # the slash redirect is GET/HEAD only
    cases.append(("GET", "/s/%s" % TOKEN[:-1]))                           # ... and well-formed tokens only
    cases.append(("GET", "/s/%s/x" % TOKEN))
    cases.append(("GET", "/s/"))
    cases.append(("GET", "/"))
    cases.append(("GET", "/S/%s/f/index.html" % TOKEN))
    cases.extend(("GET", f(p)) for p in TRAVERSALS)
    cases.extend((m, f("index.html")) for m in ("POST", "PUT", "DELETE", "PATCH", "TRACE", "FOO"))
    for method, path in cases:
        status, headers, body = env.request(method, path)
        assert status == 404, (method, path, status)
        assert body == reference, (method, path)
        assert headers["access-control-allow-origin"] == "*", path
        assert headers["access-control-expose-headers"] == EXPOSE
        assert headers["connection"] == "close"
        assert headers["x-content-type-options"] == "nosniff"
    # raw-socket forms http.client refuses to send
    for raw_path in (f("index.html\\").encode(), f("data\\table.parquet").encode(), f("index.html").encode() + b"\x00",
                     f("").encode() + b"\xe9.txt", f("my file \xc3\xa9.txt").encode("latin-1")):
        out = env.raw(b"GET " + raw_path + b" HTTP/1.1\r\nHost: x\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 404 "), (raw_path, out[:80])
        assert out.endswith(reference)
    # over-long request line (stdlib 414) and HTTP/0.9 are the uniform 404 too
    out = env.raw(b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\nHost: x\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 404 ") and out.endswith(reference)
    out = env.raw(b"GET /s/" + TOKEN.encode() + b"/\r\n\r\n")
    assert b"404" in out.split(b"\r\n", 1)[0] and out.endswith(reference)
    out = env.raw(b"GARBAGE\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 404 ") and out.endswith(reference)
    # a body is never read: the response arrives without the server waiting for it, and the connection closes
    out = env.raw(b"POST " + f("index.html").encode() + b" HTTP/1.1\r\nHost: x\r\nContent-Length: 100000\r\n"
                  b"Expect: 100-continue\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 404 ") and b"100 Continue" not in out and out.endswith(reference)
    # revoked (state removed), expired, not live, lab audience
    env.clock[0] += 86400 * 2
    assert env.request("GET", f("index.html"))[2] == reference
    assert env.request("GET", "/s/%s/" % TOKEN)[0] == 404
    env.clock[0] -= 86400 * 2
    write_state(env.root, env.token_hash, dict(env.state, state="revoked"))
    assert env.request("GET", f("index.html"))[2] == reference
    write_state(env.root, env.token_hash, dict(env.state, audience="lab"))
    status, _, body = env.request("GET", f("index.html"))
    assert status == 404 and body == reference
    assert env.request("GET", "/s/%s/" % TOKEN)[2] == reference
    remove_state(env.root, env.token_hash)
    assert env.request("GET", f("index.html"))[2] == reference


def test_file_missing_on_disk_or_wrong_size_is_404(env):
    reference = _not_found(env)
    (env.root / "shr-1" / "files" / "index.html").write_bytes(b"short")
    assert env.request("GET", f("index.html"))[2] == reference
    (env.root / "shr-1" / "files" / "doc.pdf").unlink()
    assert env.request("GET", f("doc.pdf"))[2] == reference


def test_bad_share_id_in_state_is_404(env):
    reference = _not_found(env)
    for bad in ("..", "by-token", "a/b", "", None, 5):
        write_state(env.root, env.token_hash, dict(env.state, share_id=bad))
        assert env.request("GET", f("index.html"))[2] == reference


def test_symlink_in_bundle_is_not_followed(env):
    reference = _not_found(env)
    target = env.root / "shr-1" / "files" / "index.html"
    target.unlink()
    target.symlink_to("/etc/hostname")
    status, _, body = env.request("GET", f("index.html"))
    assert status == 404 and body == reference
    # an intermediate directory replaced by a symlink is not followed either
    data = env.root / "shr-1" / "files" / "data"
    elsewhere = env.root.parent / "elsewhere"
    data.rename(elsewhere)
    data.symlink_to(elsewhere)
    status, _, body = env.request("GET", f("data/table.parquet"))
    assert status == 404 and body == reference
    # the share directory itself, too
    share_dir = env.root / "shr-1"
    moved = env.root.parent / "moved-share"
    share_dir.rename(moved)
    share_dir.symlink_to(moved)
    assert env.request("GET", f("pic.svg"))[2] == reference


def test_symlinked_state_file_is_not_followed(env):
    reference = _not_found(env)
    state = env.root / "by-token" / env.token_hash / "state.json"
    real = env.root.parent / "real-state.json"
    state.rename(real)
    state.symlink_to(real)
    assert env.request("GET", f("index.html"))[2] == reference


# ----------------------------------------------------------------------------- Range

def test_range_matrix(env):
    size = len(BODY)
    etag = '"%s"' % _sha(BODY)
    p = f("data/table.parquet")
    status, h, body = env.request("GET", p, {"Range": "bytes=0-99"})
    assert status == 206 and body == BODY[:100]
    assert h["content-range"] == "bytes 0-99/%d" % size and h["content-length"] == "100"
    assert h["accept-ranges"] == "bytes"
    status, h, body = env.request("GET", p, {"Range": "bytes=-8"})          # suffix
    assert status == 206 and body == BODY[-8:] and h["content-range"] == "bytes %d-%d/%d" % (size - 8, size - 1, size)
    status, h, body = env.request("GET", p, {"Range": "bytes=-999999"})     # suffix longer than the file
    assert status == 206 and body == BODY and h["content-range"] == "bytes 0-%d/%d" % (size - 1, size)
    status, h, body = env.request("GET", p, {"Range": "bytes=10000-"})      # open-ended
    assert status == 206 and body == BODY[10000:] and h["content-length"] == str(size - 10000)
    status, h, body = env.request("GET", p, {"Range": "bytes=10000-999999"})  # end clamped
    assert status == 206 and body == BODY[10000:]
    status, h, body = env.request("GET", p, {"Range": "bytes=%d-" % size})  # past EOF
    assert status == 416 and h["content-range"] == "bytes */%d" % size
    assert h["access-control-allow-origin"] == "*"
    status, h, body = env.request("GET", p, {"Range": "bytes=-0"})
    assert status == 416
    # multi-range: satisfiable -> full 200; all unsatisfiable -> 416
    status, h, body = env.request("GET", p, {"Range": "bytes=0-1,5-6"})
    assert status == 200 and body == BODY and "content-range" not in h
    status, h, body = env.request("GET", p, {"Range": "bytes=%d-,%d-" % (size, size + 5)})
    assert status == 416 and h["content-range"] == "bytes */%d" % size
    # syntactically invalid ranges are ignored (full 200)
    for bad in ("bytes=5-1", "items=0-1", "bytes=a-b", "bytes=", "bytes=0-1,x"):
        status, h, body = env.request("GET", p, {"Range": bad})
        assert status == 200 and body == BODY, bad
    # If-Range: matching ETag honours Range, mismatched or a date serves the full body
    status, h, body = env.request("GET", p, {"Range": "bytes=0-3", "If-Range": etag})
    assert status == 206 and body == BODY[:4]
    status, h, body = env.request("GET", p, {"Range": "bytes=0-3", "If-Range": '"deadbeef"'})
    assert status == 200 and body == BODY
    status, h, body = env.request("GET", p, {"Range": "bytes=0-3", "If-Range": "W/" + etag})
    assert status == 200 and body == BODY
    status, h, body = env.request("GET", p, {"Range": "bytes=0-3", "If-Range": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert status == 200 and body == BODY
    # HEAD: same headers, no body
    status, h, body = env.request("HEAD", p)
    assert status == 200 and body == b"" and h["content-length"] == str(size) and h["etag"] == etag
    status, h, body = env.request("HEAD", p, {"Range": "bytes=-8"})
    assert status == 206 and body == b"" and h["content-length"] == "8"
    # zero-byte file
    status, h, body = env.request("GET", f("empty.txt"))
    assert status == 200 and body == b"" and h["content-length"] == "0"
    status, h, body = env.request("GET", f("empty.txt"), {"Range": "bytes=0-"})
    assert status == 416 and h["content-range"] == "bytes */0"
    status, h, body = env.request("GET", f("empty.txt"), {"Range": "bytes=-5"})
    assert status == 416


def test_keep_alive_survives_several_range_requests(env):
    conn = http.client.HTTPConnection("127.0.0.1", env.port, timeout=10)
    try:
        for start in (0, 100, 5000):
            conn.request("GET", f("data/table.parquet"), headers={"Range": "bytes=%d-%d" % (start, start + 9)})
            resp = conn.getresponse()
            assert resp.status == 206 and resp.read() == BODY[start:start + 10]
    finally:
        conn.close()


def test_large_file_streams_in_chunks_and_tolerates_disconnect(tmp_path):
    big = os.urandom(3 * 1024 * 1024 + 17)
    e = Env(tmp_path, files={"index.html": b"x", "big.bin": big})
    try:
        status, h, body = e.request("GET", f("big.bin"))
        assert status == 200 and body == big and h["content-length"] == str(len(big))
        # a client that disconnects mid-body does not take the server down
        with socket.create_connection(("127.0.0.1", e.port), timeout=10) as s:
            s.sendall(b"GET " + f("big.bin").encode() + b" HTTP/1.1\r\nHost: x\r\n\r\n")
            s.recv(1024)
        status, _, body = e.request("GET", f("big.bin"), {"Range": "bytes=-17"})
        assert status == 206 and body == big[-17:]
    finally:
        e.close()


# ----------------------------------------------------------------------------- headers

def _assert_cors(h):
    assert h["access-control-allow-origin"] == "*"
    assert h["access-control-expose-headers"] == EXPOSE


def test_headers_exact(env):
    status, h, _ = env.request("GET", f("index.html"))
    assert status == 200
    assert h["content-security-policy"] == CSP
    assert h["x-content-type-options"] == "nosniff"
    assert h["cache-control"] == "private, no-cache"
    assert h["referrer-policy"] == "no-referrer"
    assert h["x-robots-tag"] == "noindex"
    assert h["etag"] == '"%s"' % _sha(FILES["index.html"])
    assert h["accept-ranges"] == "bytes"
    assert "content-disposition" not in h
    assert h["server"] == "herdr-share"
    _assert_cors(h)
    for name in ("pic.svg", "data/table.parquet", "empty.txt"):
        status, h, _ = env.request("GET", f(name))
        assert status == 200 and h["content-security-policy"] == CSP, name
    status, h, _ = env.request("GET", f("pic.svg"))
    assert h["content-type"] == "image/svg+xml"
    status, h, _ = env.request("GET", f("doc.pdf"))
    assert status == 200
    assert h["content-type"] == "application/pdf"
    assert h["content-disposition"] == "inline"
    assert h["x-content-type-options"] == "nosniff"
    assert h["content-security-policy"] == "frame-ancestors 'none'"
    _assert_cors(h)
    status, h, _ = env.request("GET", f("data/table.parquet"), {"Range": "bytes=0-1"})
    assert status == 206 and h["content-security-policy"] == CSP
    _assert_cors(h)
    status, h, _ = env.request("GET", f("index.html"), {"If-None-Match": '"%s"' % _sha(FILES["index.html"])})
    assert status == 304
    _assert_cors(h)
    status, h, _ = env.request("GET", f("missing"))
    assert status == 404
    _assert_cors(h)
    # OPTIONS preflight
    for path in (f("data/table.parquet"), f("anything"), "/s/%s/" % TOKEN):
        status, h, body = env.request("OPTIONS", path, {"Origin": "null", "Access-Control-Request-Method": "GET",
                                                        "Access-Control-Request-Headers": "range"})
        assert status == 204 and body == b""
        assert h["access-control-allow-methods"] == "GET, HEAD, OPTIONS"
        assert h["access-control-allow-headers"] == "Range, If-Range, If-None-Match, If-Match"
        assert h["access-control-max-age"] == "600"
        _assert_cors(h)
    # preflight outside /s/ is the uniform 404
    status, h, body = env.request("OPTIONS", "/elsewhere")
    assert status == 404


FETCH_DIRECTIVES = ("default-src", "script-src", "style-src", "img-src", "font-src", "connect-src", "worker-src")


def _directives(policy):
    out = {}
    for part in policy.split(";"):
        name, *sources = part.split()
        out[name] = sources
    return out


def _assert_token_scoped(policy, origin, token):
    """Every fetch directive is the plain one plus exactly ``<origin>/s/<token>/``; no other host anywhere."""
    plain, scoped = _directives(CSP), _directives(policy)
    assert set(scoped) == set(plain)
    source = f"{origin}/s/{token}/"
    for name, sources in scoped.items():
        if name in FETCH_DIRECTIVES:
            assert sources[0] == "'self'" and sources[1] == source and sources[2:] == plain[name][1:], name
        else:
            assert sources == plain[name], name
    hosts = [src for srcs in scoped.values() for src in srcs if "://" in src]
    assert set(hosts) == {source}


def test_csp_names_only_its_own_token_prefix(tmp_path):
    e = Env(tmp_path, config_extra={"public_url": "https://Share.Example/"})
    try:
        write_state(e.root, _sha(OTHER_TOKEN.encode()), e.state)          # a second link to the same bundle
        for path, headers in ((f("index.html"), None), (f("data/table.parquet"), {"Range": "bytes=-4"}),
                              (f("pic.svg"), None), (f("empty.txt"), None)):
            status, h, _ = e.request("GET", path, headers)
            assert status in (200, 206), path
            _assert_token_scoped(h["content-security-policy"], "https://share.example", TOKEN)
            assert OTHER_TOKEN not in h["content-security-policy"]
        status, h, _ = e.request("GET", f"/s/{OTHER_TOKEN}/f/index.html")
        assert status == 200
        _assert_token_scoped(h["content-security-policy"], "https://share.example", OTHER_TOKEN)
        assert TOKEN not in h["content-security-policy"]
        status, h, _ = e.request("HEAD", f("index.html"), {"Host": "evil.example"})   # Host is never trusted
        assert "evil" not in h["content-security-policy"]
        _assert_token_scoped(h["content-security-policy"], "https://share.example", TOKEN)
        # PDFs keep their own minimal policy; the redirect, the preflight and every 404 carry no token source
        status, h, _ = e.request("GET", f("doc.pdf"))
        assert status == 200 and h["content-security-policy"] == "frame-ancestors 'none'"
        status, h, _ = e.request("GET", f"/s/{TOKEN}/")
        assert status == 302 and "content-security-policy" not in h
        status, h, _ = e.request("OPTIONS", f("index.html"))
        assert status == 204 and "content-security-policy" not in h
        status, h, _ = e.request("GET", f("missing"))
        assert status == 404 and h["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'; sandbox"
    finally:
        e.close()


@pytest.mark.parametrize("public_url", [None, "", "http://share.example", "https://share.example/base/",
                                        "https://share.example/?q", "https://user@share.example", "not a url", 42])
def test_csp_without_a_bare_https_public_origin_keeps_self_only(tmp_path, public_url):
    e = Env(tmp_path, config_extra={"public_url": public_url})
    try:
        status, h, _ = e.request("GET", f("index.html"), {"Host": "evil.example"})
        assert status == 200 and h["content-security-policy"] == CSP
    finally:
        e.close()


def test_sandbox_csp_refuses_a_malformed_token():
    assert share_public.sandbox_csp("https://share.example", "short") == CSP
    assert share_public.sandbox_csp("https://share.example", TOKEN[:-1] + ";") == CSP
    assert share_public.sandbox_csp("https://share.example", None) == CSP
    assert share_public.sandbox_csp(None, TOKEN) == CSP
    _assert_token_scoped(share_public.sandbox_csp("https://share.example", TOKEN), "https://share.example", TOKEN)


def test_etag_304(env):
    etag = '"%s"' % _sha(BODY)
    p = f("data/table.parquet")
    for value in (etag, "W/" + etag, '"x", ' + etag, "*"):
        status, h, body = env.request("GET", p, {"If-None-Match": value})
        assert status == 304 and body == b"", value
        assert h["etag"] == etag
    status, h, body = env.request("HEAD", p, {"If-None-Match": etag})
    assert status == 304
    status, h, body = env.request("GET", p, {"If-None-Match": '"other"'})
    assert status == 200 and body == BODY
    # If-None-Match wins over Range
    status, h, body = env.request("GET", p, {"If-None-Match": etag, "Range": "bytes=0-1"})
    assert status == 304
    # If-Match: mismatch -> 412, match -> normal
    status, h, body = env.request("GET", p, {"If-Match": '"other"'})
    assert status == 412
    _assert_cors(h)
    status, h, body = env.request("GET", p, {"If-Match": etag, "Range": "bytes=0-1"})
    assert status == 206 and body == BODY[:2]


# ----------------------------------------------------------------------------- revoke / expiry

def test_revoke_takes_effect_on_next_request(env):
    conn = http.client.HTTPConnection("127.0.0.1", env.port, timeout=10)
    try:
        conn.request("GET", f("index.html"))
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == FILES["index.html"]
        (env.root / "by-token" / env.token_hash / "state.json").unlink()
        conn.request("GET", f("index.html"))      # same keep-alive connection
        resp = conn.getresponse()
        assert resp.status == 404
        resp.read()
    finally:
        conn.close()
    # republished with a changed file list: the cache re-stats and sees the change
    write_state(env.root, env.token_hash, dict(env.state, files=[x for x in env.state["files"] if x["name"] != "pic.svg"]))
    assert env.request("GET", f("index.html"))[0] == 200
    assert env.request("GET", f("pic.svg"))[0] == 404


def test_expiry_uses_injected_clock(env):
    expires = env.clock[0] + 86400
    assert env.request("GET", f("index.html"))[0] == 200
    env.clock[0] = expires - 1
    assert env.request("GET", f("index.html"))[0] == 200
    env.clock[0] = expires
    assert env.request("GET", f("index.html"))[0] == 404
    env.clock[0] = expires - 1
    assert env.request("GET", f("index.html"))[0] == 200


def test_load_state_rules(env):
    now = env.clock[0]
    assert load_state(env.root, TOKEN, now)["share_id"] == "shr-1"
    assert load_state(env.root, TOKEN, now + 86400) is None
    assert load_state(env.root, TOKEN + "\n", now) is None
    assert load_state(env.root, TOKEN[:-1], now) is None
    assert load_state(env.root, "../" + TOKEN[3:], now) is None
    assert load_state(env.root, OTHER_TOKEN, now) is None
    for patch in ({"state": "pending"}, {"expires_at": "not a date"}, {"expires_at": None}, {"files": "x"},
                  {"entry": 5}):
        write_state(env.root, env.token_hash, dict(env.state, **patch))
        assert load_state(env.root, TOKEN, now) is None, patch
    # lab shares may have no expiry
    write_state(env.root, env.token_hash, dict(env.state, audience="lab", expires_at=None))
    assert load_state(env.root, TOKEN, now)["audience"] == "lab"
    # tz-naive expiry is read as UTC
    naive = datetime.fromtimestamp(now + 10, UTC).replace(tzinfo=None).isoformat()
    write_state(env.root, env.token_hash, dict(env.state, expires_at=naive))
    assert load_state(env.root, TOKEN, now) is not None
    assert load_state(env.root, TOKEN, now + 10) is None
    (env.root / "by-token" / env.token_hash / "state.json").write_text("{not json")
    assert load_state(env.root, TOKEN, now) is None


# ----------------------------------------------------------------------------- events

def test_events_appended_not_tokens(env, capfd):
    env.request("GET", "/s/%s/" % TOKEN)
    env.request("GET", f("index.html"))
    env.request("GET", f("data/table.parquet"), {"Range": "bytes=0-1"})
    env.request("GET", f("missing.html"))
    env.request("GET", f("missing.html%00"))
    env.request("GET", "/s/%s/f/index.html" % OTHER_TOKEN)
    lines = env.event_lines()
    assert lines
    parsed = [ShareStore._parse_line(raw) for raw in lines]
    assert all(p is not None for p in parsed), lines
    kinds = [p[1] for p in parsed]
    assert "opened" in kinds and "denied" in kinds
    for share_id, kind, actor, at, detail in parsed:
        assert share_id == "shr-1" and actor and at
    opened = [json.loads(raw) for raw in lines if json.loads(raw)["kind"] == "opened"]
    assert {"share_id", "kind", "actor", "at"} <= set(opened[0])
    denied = [json.loads(raw) for raw in lines if json.loads(raw)["kind"] == "denied"]
    assert denied[0]["detail"]["reason"] == "not_in_bundle"
    assert "missing" not in json.dumps(denied)  # attacker-chosen paths are never recorded
    text = env.events.read_bytes()
    captured = capfd.readouterr()
    for secret in (TOKEN, OTHER_TOKEN, env.token_hash, _sha(OTHER_TOKEN.encode())):
        assert secret.encode() not in text
        assert secret not in captured.out and secret not in captured.err
    # denied events are rate-limited per reason
    before = len(env.event_lines())
    for _ in range(200):
        env.request("GET", f("nope.html"))
    denied_now = len(env.event_lines()) - before
    assert 0 < denied_now <= share_public.DENIED_PER_MINUTE
    # a minute later the limiter has room again
    env.clock[0] += 61
    env.request("GET", f("nope.html"))
    assert len(env.event_lines()) == before + denied_now + 1


def test_events_file_cap_drops_and_counts(env, monkeypatch):
    monkeypatch.setattr(share_public, "EVENTS_MAX_BYTES", 600)
    for i in range(20):
        env.clock[0] += 1
        env.request("GET", f("index.html"))
    size = env.events.stat().st_size
    assert 0 < size <= 600
    assert env.server.events.dropped > 0
    assert all(ShareStore._parse_line(raw) for raw in env.event_lines())


def test_events_file_follows_the_workers_rotation(env, monkeypatch, caplog):
    """The worker renames events.jsonl to .1; the next append creates a fresh, readable file (O_CREAT per append),
    and a full file is reported through the rate-limited log, not once per dropped line."""
    import stat as st
    env.clock[0] += 1
    env.request("GET", f("index.html"))
    assert env.events.exists()
    os.rename(env.events, env.events.with_name("events.jsonl.1"))
    env.clock[0] += 1
    env.request("GET", f("index.html"))
    assert env.events.exists() and st.S_IMODE(env.events.stat().st_mode) == 0o644
    assert len(env.event_lines()) == 1
    monkeypatch.setattr(share_public, "EVENTS_MAX_BYTES", 1)
    share_public._log_limiter._windows.clear()
    with caplog.at_level("WARNING", logger="herdr.share_public"):
        for _ in range(share_public.LOG_PER_MINUTE + 15):
            env.clock[0] += 1
            env.request("GET", f("index.html"))
    full = [r for r in caplog.records if "events file is full" in r.getMessage()]
    assert 0 < len(full) <= share_public.LOG_PER_MINUTE


def test_errors_never_log_the_token(env, capfd, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom " + TOKEN)
    monkeypatch.setattr(share_public, "_check_state", boom)  # an internal failure while handling a request
    status, h, body = env.request("GET", "/s/%s/" % TOKEN)
    assert status == 404 and h["access-control-allow-origin"] == "*" and body == share_public.NOT_FOUND_BODY
    monkeypatch.undo()
    env.server.events.append = boom  # an event-write failure still serves the file
    status, h, body = env.request("GET", f("index.html"))
    assert status == 200 and body == FILES["index.html"]
    out = env.raw(b"GET /s/" + TOKEN.encode() + b"/ HTTP/1.1\r\n" + b"X-Many: y\r\n" * 120 + b"\r\n")  # stdlib 431
    assert out.startswith(b"HTTP/1.1 404 ") and out.endswith(share_public.NOT_FOUND_BODY)
    captured = capfd.readouterr()
    assert TOKEN not in captured.out and TOKEN not in captured.err


def test_state_index_is_built_once_per_state_file(env, monkeypatch):
    calls = []
    real = share_public._build_index

    def counting(files):
        calls.append(1)
        return real(files)
    monkeypatch.setattr(share_public, "_build_index", counting)
    share_public._state_cache.clear()
    for _ in range(5):
        status, _, _ = env.request("GET", f("data/table.parquet"), {"Range": "bytes=0-9"})
        assert status == 206
    assert len(calls) == 1
    # a republish (new inode) is seen by the next request and rebuilds once
    write_state(env.root, env.token_hash, dict(env.state, files=[x for x in env.state["files"] if x["name"] != "pic.svg"]))
    assert env.request("GET", f("pic.svg"))[0] == 404
    assert env.request("GET", f("index.html"))[0] == 200
    assert len(calls) == 2
    # the per-request state is a copy: mutating it does not touch the cache
    state = load_state(env.root, TOKEN, env.clock[0])
    state["entry"] = "mutated"
    assert load_state(env.root, TOKEN, env.clock[0])["entry"] == "index.html"


# ----------------------------------------------------------------------------- fix round 1

SMUGGLE_SECOND = b"GET /s/%s/f/index.html HTTP/1.1\r\nHost: x\r\n\r\n" % TOKEN.encode()


@pytest.mark.parametrize("framing", [
    b"Content-Length: 0\r\nContent-Length: %d\r\n\r\n" % len(SMUGGLE_SECOND),
    b"Transfer-Encoding:\r\nTransfer-Encoding: chunked\r\n\r\n",
    b"Transfer-Encoding: chunked\r\n\r\n",
    b"Content-Length: 5\r\n\r\nhello",
    b"Content-Length: %d\r\nExpect: 100-continue\r\n\r\n" % len(SMUGGLE_SECOND),
    b"Content-Length: 00\r\n\r\n",
    b"Content-Length:  0 \r\nContent-Length: 0\r\n\r\n",
])
def test_body_framing_never_yields_a_second_request(env, framing):
    first = b"GET " + f("index.html").encode() + b" HTTP/1.1\r\nHost: x\r\n" + framing
    out = env.raw(first + SMUGGLE_SECOND)   # raw() reads until the server closes
    assert out.count(b"HTTP/1.1 ") == 1, out[:300]
    assert out.startswith(b"HTTP/1.1 200 ")
    assert b"\r\nConnection: close\r\n" in out.split(b"\r\n\r\n", 1)[0] + b"\r\n"
    assert b"100 Continue" not in out


def test_single_zero_content_length_keeps_alive(env):
    out = env.raw(b"GET " + f("index.html").encode() + b" HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n"
                  + SMUGGLE_SECOND.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n"))
    assert out.count(b"HTTP/1.1 200 ") == 2


def test_events_file_is_world_readable_despite_umask(env):
    old = os.umask(0o027)
    try:
        env.request("GET", f("index.html"))
    finally:
        os.umask(old)
    assert env.events.exists()
    assert env.events.stat().st_mode & 0o777 == 0o644


def test_existing_0640_events_file_is_made_0644(env):
    env.events.write_bytes(b"")
    os.chmod(env.events, 0o640)
    env.request("GET", f("index.html"))
    assert env.events.stat().st_mode & 0o777 == 0o644
    assert env.event_lines()


def test_denied_budget_is_per_share(env):
    other = {"index.html": b"<p>b</p>"}
    build_bundle(env.root / "shr-2", [(n, _sha(b), len(b), [b]) for n, b in other.items()],
                 entry=None, limits=BundleLimits(1 << 20, 10))
    write_state(env.root, _sha(OTHER_TOKEN.encode()), dict(
        env.state, share_id="shr-2", entry="index.html",
        files=[{"name": "index.html", "sha256": _sha(other["index.html"]), "size": len(other["index.html"]),
                "content_type": "text/html; charset=utf-8"}]))
    for _ in range(share_public.DENIED_PER_MINUTE + 10):
        env.request("GET", f("%2e%2e"))            # share A floods bad_path
    env.request("GET", "/s/%s/f/%%2e%%2e" % OTHER_TOKEN)
    denied = [json.loads(raw) for raw in env.event_lines() if json.loads(raw)["kind"] == "denied"]
    assert sum(1 for d in denied if d["share_id"] == "shr-1") == share_public.DENIED_PER_MINUTE
    assert [d["detail"]["reason"] for d in denied if d["share_id"] == "shr-2"] == ["bad_path"]


@pytest.mark.parametrize("defect", [b"Broken header line\r\n", b" folded-continuation-first\r\n", b"X:\r\n:no-name\r\n"])
def test_malformed_header_lines_close_the_connection(env, defect):
    """A malformed header line makes the stdlib parser stop early, hiding a later Content-Length from the body check:
    the request still gets one response and the connection closes, so the hidden body is never parsed as a request."""
    first = (b"GET " + f("index.html").encode() + b" HTTP/1.1\r\nHost: x\r\n" + defect
             + b"Content-Length: %d\r\n\r\n" % len(SMUGGLE_SECOND))
    out = env.raw(first + SMUGGLE_SECOND)
    assert out.count(b"HTTP/1.1 ") == 1, out[:300]
    assert b"\r\nConnection: close\r\n" in out.split(b"\r\n\r\n", 1)[0] + b"\r\n"


# ---------------------------------------------------------------------------- "Shared by" bar on HTML pages (plan 5, Task 8)

BAR_MARK = b"data-herdr-shared-by"
HOSTILE_NAME = "<img src=x onerror=alert(1)>&\"'"
SCRIPTY = (b"<!doctype html><html><head><!-- <body> --><script>var s='<body>';</script><title><body></title></head>"
           b"<BODY class=x onload=1><p>hello</p></body></html>")
NO_ANCHOR = b"<p>no html, head or body at all</p>"
BANNER_FILES = {"index.html": SCRIPTY, "bare.html": NO_ANCHOR, "n.txt": b"plain <b>text</b>",
                "pic.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>"}


def banner_env(tmp_path, name=HOSTILE_NAME, **over):
    return Env(tmp_path, files=BANNER_FILES, state_extra={"shared_by": name} if name is not None else {}, **over)


def test_public_member_html_page_has_one_escaped_bar_before_content(tmp_path):
    e = banner_env(tmp_path)
    try:
        status, h, body = e.request("GET", f("index.html"))
        assert status == 200 and body.count(BAR_MARK) == 1
        assert b"<img" not in body and b"Shared by &lt;img src=x onerror=alert(1)&gt;&amp;&quot;&#x27;" in body
        assert "content was not reviewed by the operator" in body.decode()
        assert body.index(BAR_MARK) < body.index(b"<iframe")
        assert b"onload=1" not in body
        assert int(h["content-length"]) == len(body) and "accept-ranges" not in h
        assert h["etag"].endswith('-b1"')
    finally:
        e.close()


def test_page_without_any_anchor_tag_gets_the_bar_first(tmp_path):
    e = banner_env(tmp_path, "Al")
    try:
        body = e.request("GET", f("bare.html"))[2]
        assert body.count(BAR_MARK) == 1 and NO_ANCHOR not in body
        assert e.request("GET", f("bare.html"), {"Sec-Fetch-Dest": "iframe"})[2] == NO_ANCHOR
    finally:
        e.close()


def test_operator_html_is_byte_identical_and_non_html_stays_raw(tmp_path):
    op = banner_env(tmp_path, None)
    try:
        status, h, body = op.request("GET", f("index.html"))
        assert body == SCRIPTY and h["etag"] == '"%s"' % hashlib.sha256(SCRIPTY).hexdigest() and "accept-ranges" in h
        assert op.request("GET", f("pic.svg"))[2] == BANNER_FILES["pic.svg"]      # operator links may carry SVG (unlabelled)
    finally:
        op.close()
    (tmp_path / "m").mkdir()
    e = banner_env(tmp_path / "m")
    try:
        assert e.request("GET", f("n.txt"))[2] == BANNER_FILES["n.txt"]
    finally:
        e.close()


def test_bar_head_etag_range_and_conditional_requests(tmp_path):
    e = banner_env(tmp_path, "Al")
    try:
        status, h, body = e.request("GET", f("index.html"))
        hs, hh, hb = e.request("HEAD", f("index.html"))
        assert hs == 200 and hb == b"" and hh["content-length"] == str(len(body)) and hh["etag"] == h["etag"]
        rs, rh, rb = e.request("GET", f("index.html"), {"Range": "bytes=0-9"})
        assert rs == 200 and rb == body                                  # a range is ignored for an injected page
        assert e.request("GET", f("index.html"), {"If-None-Match": h["etag"]})[0] == 304
        raw = '"%s"' % hashlib.sha256(SCRIPTY).hexdigest()
        st, _, labelled = e.request("GET", f("index.html"), {"If-None-Match": raw})
        assert st == 200 and labelled == body                              # the unlabelled ETag never revalidates to a bare page
        assert e.request("GET", f("index.html"), {"If-Match": raw})[0] == 412
    finally:
        e.close()


def test_lab_member_html_first_page_shows_the_bar(tmp_path):
    from tests.control_plane.test_share_annotate import base, make_env
    env = make_env(tmp_path, files=BANNER_FILES, state_extra={"shared_by": "Alice"})
    try:
        for headers in ({}, {"Sec-Fetch-Dest": "document"}):
            status, _, body = env.request("GET", base(kind="f") + "index.html", headers)
            assert status == 200 and body.count(BAR_MARK) == 1 and b"Shared by Alice" in body
        assert b"data-herdr-mode-switch" in body and body.index(BAR_MARK) < body.index(b"data-herdr-mode-switch")
        assert BAR_MARK not in env.request("GET", base(kind="f") + "n.txt")[2]
    finally:
        env.close()


# ---------------------------------------------------------------------------- the bar must be effective, or the page is a 404

DECOYS = {
    "attribute": b'<div title="<body>">x</div><body><p>real</p></body>',
    "template": b"<template><body></template><p>real</p>",
    "noscript": b"<noscript><body></noscript><p>real</p>",
    "xmp": b"<xmp><body></xmp><p>real</p>",
    "iframe": b"<iframe><body></iframe><p>real</p>",
    "select": b"<select><body></select><p>real</p>",
    "cdata": b"<svg><![CDATA[<body>]]></svg><p>real</p>",
    "pi": b"<?pi <body> ?><p>real</p>",
    "double-escaped-script": b"<script><!--<script></script><body>--></script><p>real</p>",
    "plaintext": b"<plaintext><body><p>real</p>",
    "frameset": b"<html><frameset><body></frameset>",
    "svg-open": b"<svg><body></svg><p>real</p>",
    "math-open": b"<math><body></math><p>real</p>",
    # round 2: tokenizer disagreements the scanner and Python's HTMLParser share (html5ever hides the bar in a template)
    "abrupt-comment-dash": b"<!doctype html><!---><template><!--><body></template><h1>visible page</h1>",
    "abrupt-comment": b"<!doctype html><!--><template><!--><body></template><h1>visible page</h1>",
    "abrupt-comment-textarea": b"<!doctype html><!---><textarea><!--><body></textarea><h1>visible page</h1>",
    "cdata-html": b"<!doctype html><html><![CDATA[ x><template><body\n]]></template><h1>visible page</h1>",
    "bogus-end-tag": b"<!doctype html></ x><template><body></template><h1>visible page</h1>",
    "bang-comment-close": b"<!doctype html><!-- x --!><template><body></template><h1>visible page</h1>",
    "svg-desc-html": b"<h1>visible page</h1><svg><desc><p></svg><body>",
    "svg-foreignobject-html": b"<svg><foreignObject><p></svg><body><h1>x</h1>",
    "math-annotation-html": b'<h1>visible page</h1><math><annotation-xml encoding="text/html"><p></math><body>',
    "math-mtext-html": b"<math><mtext><b></math><body>",
    "frameset-then-body": b"<frameset></frameset><body>x",
    "frameset-frame": b'<html><head></head><frameset cols="*"><frame src=a></frameset><body>',
    "form-dialog": b"<form><dialog></form><body></dialog><h1>visible</h1>",
    "form-details": b"<form><details></form><body></details><h1>visible</h1>",
    "form-object": b"<form><object data=x></form><body></object><h1>visible</h1>",
    "div-hidden": b"<div hidden><body><h1>visible</h1>",
    "text-before-body": b"hello<body><h1>visible</h1>",
    "dashdash-in-comment": b"<!doctype html><!-- a -- b --><template><body></template><h1>visible page</h1>",
}


def _effective_or_404(env, name):
    status, _, body = env.request("GET", f(name))
    assert status == 404 or (status == 200 and body.count(BAR_MARK) == 1), (status, body[:200])
    return status


@pytest.mark.parametrize("decoy", sorted(DECOYS))
def test_decoys_never_give_a_200_without_an_effective_bar(tmp_path, decoy):
    e = Env(tmp_path, files={"index.html": DECOYS[decoy]}, state_extra={"shared_by": "Al"})
    try:
        status = _effective_or_404(e, "index.html")
        assert status == 404
    finally:
        e.close()


def test_uppercase_tags_without_attributes_and_an_empty_file(tmp_path):
    files = {"index.html": b"<!DOCTYPE HTML><HTML><HEAD><TITLE>t</TITLE></HEAD><BODY><P>x</P></BODY></HTML>",
             "empty.html": b""}
    e = Env(tmp_path, files=files, state_extra={"shared_by": "Al"})
    try:
        body = e.request("GET", f("index.html"))[2]
        assert body.count(BAR_MARK) == 1 and body.index(BAR_MARK) < body.index(b"<iframe")
        assert e.request("GET", f("empty.html"))[2].count(BAR_MARK) == 1
    finally:
        e.close()


@pytest.mark.parametrize("name,data", [
    ("utf16", "<html><body>hi</body></html>".encode("utf-16")),
    ("utf32", "<html><body>hi</body></html>".encode("utf-32")),
    ("nul", b"\x00<html><body>hi</body></html>"),
    ("over-cap", b"<html><body>" + b"x" * (share_public.MODE_SWITCH_MAX_BYTES + 1) + b"</body></html>")])
def test_unlabelable_html_is_a_404_not_an_unlabelled_page(tmp_path, name, data):
    e = Env(tmp_path, files={"index.html": data}, state_extra={"shared_by": "Al"})
    op = Env(tmp_path / "op", files={"index.html": data}) if (tmp_path / "op").mkdir() is None else None
    try:
        assert e.request("GET", f("index.html"))[0] == 404
        assert op.request("GET", f("index.html"))[2] == data           # an operator link is untouched
    finally:
        e.close()
        op.close()


FUZZ_PIECES = [b"<html>", b"<head>", b"</head>", b"<body>", b"<BODY a='1'>", b"</body>", b"<!--", b"-->", b"<script>",
               b"</script>", b"<style>", b"</style>", b"<template>", b"</template>", b"<noscript>", b"<xmp>", b"<iframe>",
               b"<select>", b"<svg>", b"<![CDATA[", b"]]>", b'<div title="', b'">', b"'", b'"', b"<textarea>",
               b"</textarea>", b"<title>", b"</title>", b"<p>", b"text", b"<?", b"?>", b"<!doctype html>", b"<plaintext>",
               b"<math>", b"<object>", b"<frameset>", b"<", b">", b"&lt;body&gt;", b"<!--<script>"]


def test_fuzz_corpus_accepted_pages_have_exactly_one_effective_bar():
    import random

    import nh3
    bar = share_public.shared_by_bar("Al")
    rng = random.Random(8)
    accepted = rejected = 0
    for _ in range(4000):
        data = b"".join(rng.choice(FUZZ_PIECES) for _ in range(rng.randint(0, 9)))
        out = share_public.labelled_html(data, "text/html; charset=utf-8", bar)
        if out is None:
            rejected += 1
            continue
        accepted += 1
        assert out.count(b"data-herdr-shared-by") == 1
        # independent oracle: html5ever (nh3) must still see the bar as an element of the cleaned document
        cleaned = nh3.clean(out.decode(), tags={"div", "html", "body", "head", "p"},
                            attributes={"div": {"data-herdr-shared-by"}}, strip_comments=True)
        assert cleaned.count("data-herdr-shared-by") == 1, out
    assert accepted > 200 and rejected > 200


# ---------------------------------------------------------------------------- the strict gate, class by class

GATE_REFUSED = {
    "cdata": b"<html><![CDATA[ x ]]><body><p>x</p>",
    "abrupt-1": b"<!--><body><p>x</p>",
    "abrupt-2": b"<!---><body><p>x</p>",
    "bang-close": b"<!-- x --!><body><p>x</p>",
    "pi": b"<?php x ?><body><p>x</p>",
    "bogus-comment": b"<!x><body><p>x</p>",
    "bad-end-tag": b"</ x><body><p>x</p>",
    "end-tag-digit": b"</1><body><p>x</p>",
    "double-dash-comment": b"<!-- a -- b --><body><p>x</p>",
    "triple-dash-close": b"<!-- a ---><body><p>x</p>",
    "unterminated-comment": b"<body><p>x</p><!-- never closed",
    "nul": b"<body><p>" + b"x" * 2000 + b"\x00</p>",             # past the first 1 KiB the encoding check does not look
    "comment-hides-tag": b"<template><!-- </template> --><body><p>x</p>",
    "script-comment": b"<script><!-- </script><body><p>x</p>",
    "commented-closer": b"<script><!-- </script> --><body><p>x</p>",
    "balanced-svg-before-anchor": b"<svg></svg><body><p>x</p>",
    "balanced-math-before-anchor": b"<math></math><body><p>x</p>",
    "balanced-template-before-anchor": b"<template></template><body><p>x</p>",
    "balanced-select-before-anchor": b"<select></select><body><p>x</p>",
    "frameset-after-body": b"<body><p>x</p><frameset></frameset>",
    "frame-alone": b"<body><frame src=a>",
    "form-dialog": b"<form><dialog></form><body></dialog><h1>x</h1>",
    "form-details": b"<form><details></form><body></details><h1>x</h1>",
    "form-object": b"<form><object data=x></form><body></object><h1>x</h1>",
    "unknown-element": b"<custom-el><body><p>x</p>",
    "div-before-body": b"<div></div><body><p>x</p>",
    "text-before-html": b"hi<html><body><p>x</p>",
    "bom-prefix": b"\xef\xbb\xbf<html><body><p>x</p>",
    "two-doctypes": b"<!doctype html><!doctype html><body><p>x</p>",
    "doctype-after-html": b"<html><!doctype html><body><p>x</p>",
    "script-tag-not-closer": b"<script></script foo><body><p>x</p>",
    "angle-in-attr": b'<meta content="<b>"><body><p>x</p>',
    "noscript-with-div": b"<head><noscript><div></div></noscript></head><body><p>x</p>",
    "selfclosing-html": b"<html/><body><p>x</p>",
    "stray-head-end": b"</head><body><p>x</p>",
    "meta-after-head": b"<head></head><meta><body><p>x</p>",
    "unclosed-template": b"<template><body><p>x</p>",
    "unclosed-xmp": b"<xmp><body><p>x</p>",
    "unclosed-iframe": b"<iframe><body><p>x</p>",
    "unclosed-noembed": b"<noembed><body><p>x</p>",
    "unclosed-noframes": b"<noframes><body><p>x</p>",
    "unclosed-noscript": b"<noscript><body><p>x</p>",
    "plaintext": b"<plaintext></plaintext><body><p>x</p>",
    "unclosed-select": b"<select><body><p>x</p>",
    "unclosed-svg": b"<svg><body><p>x</p>",
    "unclosed-math": b"<math><body><p>x</p>",
    "attr-tag": b'<a title="<template>"><body><p>x</p>',
}
GATE_ACCEPTED = {
    "plain": b"<!doctype html><html><head><title>t</title></head><body><p>x</p></body></html>",
    "comment": b"<!doctype html><!-- fine --><html><body><!-- also fine --><p>x</p>",
    "style-script": b"<head><style>p{}</style><script>var a = 1 < 2;</script></head><body>",
    "commented-pair": b"<head><!-- <script src=a.js></script> --></head><body><p>x</p>",
    "svg-after-anchor": b"<body><svg><desc><p></svg><math><mtext><b></math><template></template><select></select>",
    "commented-opener": b"<!-- <template> --><body><p>x</p>",
    "full-head": (b"<!DOCTYPE html>\n<!-- c --><html lang=en><head><meta charset=utf-8><base href=/><link rel=x href=y>"
                  b"<title>a <b> title</title><style>p{}</style><script src=a.js></script>"
                  b"<noscript><style>p{}</style><meta name=a></noscript></head>\n<body class=a>"),
    "selfclosing-script-swallows-anchor": b"<script/><body><p>x</p>",   # no anchor is found, so the bar goes first
    "double-body": b"<body><body>",
    "html-only": b"<html lang=en><p>x</p>",
    "doctype-only": b"<!doctype html><p>x</p>",
    "framework-word": b"<body><p>a frame of reference, framed</p>",
    "closed-noscript": b"<head><noscript><style>p{}</style></noscript></head><body>",
    "raw-after-anchor": b"<body><template><body><textarea>",
    # an unclosed raw-text element swallows the would-be anchor, so the bar goes first (offset 0) and is top-level
    "unclosed-script-no-anchor": b"<script><body><p>x</p>",
    "unclosed-textarea-no-anchor": b"<textarea><body><p>x</p>",
    "no-anchor": b"<p>just a fragment</p>",
    "empty": b"",
}


@pytest.mark.parametrize("name", sorted(GATE_REFUSED))
def test_the_gate_refuses_every_ambiguous_construct(name):
    data = GATE_REFUSED[name]
    cut = share_public._anchor_index(data) or 0
    # the gate alone, not the HTMLParser check behind it: each refusal class is pinned by its own page
    assert not (share_public._well_formed_markup(data) and share_public._prefix_allowed(data[:cut]))
    assert share_public.labelled_html(data, "text/html", share_public.shared_by_bar("Al")) is None


@pytest.mark.parametrize("name", sorted(GATE_ACCEPTED))
def test_the_gate_still_labels_ordinary_pages(name):
    out = share_public.labelled_html(GATE_ACCEPTED[name], "text/html", share_public.shared_by_bar("Al"))
    assert out is not None and out.count(b"data-herdr-shared-by") == 1


GRAMMAR = [b"<meta charset=utf-8>", b"<link rel=a href=b>", b"<base href=/>", b"<div>", b"<span hidden>", b"\n", b"<!doctype html>", b"<html>", b"<head>", b"</head>", b"<body>", b"<body class=a>", b"</body>", b"</html>",
           b"<p>", b"</p>", b"text", b"<h1>x</h1>", b"<title>t</title>", b"<style>p{}</style>", b"<script>1</script>",
           b"<!-- ok -->", b"<!--", b"-->", b"<!-->", b"<!--->", b"--!>", b"<!-- a -- b -->", b"<![CDATA[", b"]]>",
           b"<?pi ", b"?>", b"<!x>", b"</ x>", b"</>", b"<template>", b"</template>", b"<textarea>", b"</textarea>",
           b"<title>", b"</title>", b"<xmp>", b"</xmp>", b"<iframe>", b"</iframe>", b"<noembed>", b"<noframes>",
           b"<noscript>", b"</noscript>", b"<plaintext>", b"<select>", b"</select>", b"<svg>", b"</svg>", b"<math>",
           b"</math>", b"<form>", b"</form>", b"<dialog>", b"</dialog>", b"<details>", b"</details>", b"<object data=x>", b"</object>",
           b"<div hidden>", b"</div>", b"<desc>", b"<foreignObject>", b"<mtext>", b'<annotation-xml encoding="text/html">', b"</frameset>", b"<frame src=a>", b"<script>", b"</script>", b"<style>", b"</style>", b'<a title="', b'">', b"'", b'"', b"<",
           b">", b"\n", b"<frameset>", b"<frameset cols=\"*\">", b"<object>", b"<!doctype html", b"&lt;"]
BYPASSES = [b"<!doctype html><!---><template><!--><body></template><h1>visible page</h1>",
            b"<!doctype html><!--><template><!--><body></template><h1>visible page</h1>",
            b"<!doctype html><html><![CDATA[ x><template><body\n]]></template><h1>visible page</h1>"]
_OUT_TAG = __import__("re").compile(r"<(/?)([a-z0-9]+)([^>]*)>")


def _oracle_bar_is_top_level(page: str) -> bool:
    """html5ever (nh3) view: exactly one bar element, and no element is open around it."""
    import nh3
    tags = {"html", "head", "body", "div", "p", "span", "title", "template", "b", "i", "a", "h1", "table", "tr", "td",
            "ul", "li", "svg", "math", "section", "form", "select", "option", "textarea", "style", "script", "pre"}
    cleaned = nh3.clean(page, tags=tags, attributes={"div": {"data-herdr-shared-by"}}, strip_comments=True,
                        clean_content_tags=set())
    if cleaned.count("data-herdr-shared-by") != 1:
        return False
    stack: list[str] = []
    pos = 0
    while (m := _OUT_TAG.search(cleaned, pos)) is not None:
        pos = m.end()
        closing, name, attrs = m.groups()
        if not closing and name in ("script", "style", "title", "textarea"):
            stack.append(name)                       # raw text / RCDATA: whatever looks like a tag up to the closer is text
            pos = cleaned.find("</" + name, pos)
            if pos < 0:
                return False
            continue
        if "data-herdr-shared-by" in attrs:
            return not stack
        if closing:
            if name in stack:
                while stack.pop() != name:
                    pass
        else:
            stack.append(name)
    return False


def test_differential_a_served_bar_is_a_real_top_level_element_for_html5ever():
    import random
    bar = share_public.shared_by_bar("Al")
    rng = random.Random(20261104)
    pages = list(BYPASSES) + [b"".join(rng.choice(GRAMMAR) for _ in range(rng.randint(0, 10))) for _ in range(6000)]
    accepted = rejected = 0
    for data in pages:
        out = share_public.labelled_html(data, "text/html; charset=utf-8", bar)
        if out is None:
            rejected += 1
            continue
        accepted += 1
        assert _oracle_bar_is_top_level(out.decode()), (data, out)
    assert accepted > 300 and rejected > 3000, (accepted, rejected)
    # head-shaped prefixes followed by a body/html anchor and a random tail: the allowlist's own territory
    head = [b"<!doctype html>", b"<html>", b"<head>", b"</head>", b"<meta charset=a>", b"<title>t</title>",
            b"<style>p{}</style>", b"<script>1</script>", b"<noscript><style>a{}</style></noscript>", b"<!-- c -->",
            b"\n", b" ", b"<link rel=a>", b"<base href=/>", b"<div>", b"<form>", b"<dialog>", b"x", b"<template>",
            b"</form>", b"<svg>", b"<p>", b"<script>", b"<title>", b"<noscript>"]
    shaped = accepted_shaped = 0
    for _ in range(4000):
        data = (b"".join(rng.choice(head) for _ in range(rng.randint(0, 8))) + rng.choice([b"<body>", b"<BODY a=1>", b"<html>"])
                + b"".join(rng.choice(GRAMMAR) for _ in range(rng.randint(0, 6))))
        out = share_public.labelled_html(data, "text/html; charset=utf-8", bar)
        shaped += 1
        if out is not None:
            accepted_shaped += 1
            assert _oracle_bar_is_top_level(out.decode()), (data, out)
    assert accepted_shaped > 500, accepted_shaped
    for data in BYPASSES:
        assert share_public.labelled_html(data, "text/html", bar) is None


# ----------------------------------------------------------------------- D9: /s/ is served on the share host only


def _get_with_host(env, path, *host_lines):
    lines = "".join(f"Host: {h}\r\n" for h in host_lines)
    out = env.raw(f"GET {path} HTTP/1.1\r\n{lines}Connection: close\r\n\r\n".encode())
    return int(out.split(b" ", 2)[1])


def test_with_a_public_host_links_are_served_on_that_host_only(tmp_path):
    e = Env(tmp_path, config_extra={"public_host": "artifacts.example.org"})
    try:
        link = "/s/%s/" % TOKEN
        assert _get_with_host(e, link, "artifacts.example.org") == 302
        assert _get_with_host(e, link, "ARTIFACTS.example.org") == 302            # Host is case-insensitive
        assert _get_with_host(e, link, "artifacts.example.org:443") == 302
        assert _get_with_host(e, f("index.html"), "artifacts.example.org") == 200
        assert _get_with_host(e, link, "old.example.org") == 404                 # the old host: no new links
        assert _get_with_host(e, link, "artifacts.example.org.evil.test") == 404
        assert _get_with_host(e, link, "artifacts.example.org", "artifacts.example.org") == 404   # duplicate Host
        assert _get_with_host(e, link, "127.0.0.1") == 404
        assert _get_with_host(e, "/s/static/x", "old.example.org") == 404
    finally:
        e.close()


def test_without_a_public_host_any_host_is_served(env):
    assert _get_with_host(env, "/s/%s/" % TOKEN, "whatever.example") == 302


# ---------------------------------------------------------------- shared writer and event helpers (final review B)
def test_write_body_closes_the_connection_when_the_client_is_gone():
    import socket

    from herdr_engineering.control_plane import share_public as sp

    class Handler:
        close_connection = False

    server_side, client_side = socket.socketpair()
    handler = Handler()
    handler.wfile = server_side.makefile("wb", buffering=0)
    client_side.close()                                         # the reader went away before the body was written
    sp._write_body(handler, b"x" * (sp.WRITE_SLICE_BYTES * 8))
    assert handler.close_connection is True
    server_side.close()


def test_write_body_delivers_every_slice_to_a_live_reader():
    import socket
    import threading

    from herdr_engineering.control_plane import share_public as sp

    class Handler:
        close_connection = False

    a, b = socket.socketpair()
    handler = Handler()
    handler.wfile = a.makefile("wb", buffering=0)
    body = bytes(range(256)) * (sp.WRITE_SLICE_BYTES // 100)
    got = bytearray()
    reader = threading.Thread(target=lambda: [got.extend(c) for c in iter(lambda: b.recv(65536), b"")])
    reader.start()
    sp._write_body(handler, body)
    a.shutdown(socket.SHUT_WR)
    reader.join(5)
    assert bytes(got) == body and handler.close_connection is False
    a.close()
    b.close()


def test_record_event_swallows_an_append_failure():
    from herdr_engineering.control_plane import share_public as sp

    def boom(*_args):
        raise OSError("disk full")

    sp._record_event(boom, "share_x", "who", "why")               # must not raise


def test_every_share_host_response_forces_referrer_policy_no_referrer(env):
    """Plan 4 C1: the header is on every response the host sends, whatever the status, so a share URL that carries a
    session never leaves in a Referer unless the (author-controlled) document itself loosens it with a meta tag."""
    etag = '"%s"' % _sha(FILES["index.html"])
    requests = [
        ("GET", f("index.html"), {}), ("HEAD", f("index.html"), {}),
        ("GET", f("data/table.parquet"), {"Range": "bytes=0-9"}),               # 206
        ("GET", f("data/table.parquet"), {"Range": "bytes=999999-"}),           # 416
        ("GET", f("index.html"), {"If-None-Match": etag}),                      # 304
        ("GET", f("index.html"), {"If-Match": '"other"'}),                      # 412
        ("OPTIONS", f("index.html"), {"Origin": "https://x.example", "Access-Control-Request-Method": "GET"}),  # 204
        ("GET", f("missing.html"), {}), ("GET", "/nothing-here", {}),           # 404
    ]
    seen = set()
    for method, path, headers in requests:
        status, got, _ = env.request(method, path, headers)
        seen.add(status)
        assert got.get("referrer-policy") == "no-referrer", (method, path, status)
    assert {200, 204, 206, 304, 404, 412, 416} <= seen


def test_public_share_of_a_report_preview_delivers_its_link_preview_meta_unsanitised(tmp_path):
    # The public route (f/) serves the generated preview bytes as they are; only the signed-in annotate view runs the
    # sanitiser (which drops meta, and which crawlers never see). So the og/twitter tags reach the public response.
    from herdr_engineering.control_plane.artifact_share_api import _report_preview
    from tests.control_plane.test_artifact_report_render import descriptor

    page = _report_preview(descriptor())
    env = Env(tmp_path, files={"preview.html": page}, entry="preview.html")
    try:
        status, headers, body = env.request("GET", f("preview.html"))
    finally:
        env.close()
    assert status == 200
    head = body.decode().split("</head>")[0]
    for needle in ('<meta property="og:title" content="', '<meta property="og:type" content="article">',
                   '<meta name="twitter:card" content="summary">', '<meta name="description" content="'):
        assert needle in head, needle


def test_author_script_only_in_sandbox(tmp_path):
    e = banner_env(tmp_path)
    try:
        status, h, body = e.request("GET", f("index.html"))
        assert status == 200 and BAR_MARK in body and b"<script>" not in body
        assert b'sandbox="allow-scripts allow-downloads"' in body
        url = f("index.html") + "?__herdr_content=1"
        status, headers, data = e.request("GET", url, {"Sec-Fetch-Dest": "iframe"})
        assert status == 200 and data == SCRIPTY
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
        assert headers["etag"] != h["etag"]
        assert e.request("GET", url, {"Sec-Fetch-Dest": "document"})[2] == body
    finally:
        e.close()


def test_framed_sibling_navigation(tmp_path):
    e = banner_env(tmp_path)
    try:
        status, headers, data = e.request("GET", f("n.txt"), {"Sec-Fetch-Dest": "iframe"})
        assert status == 200 and data == BANNER_FILES["n.txt"]
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
        direct = e.request("GET", f("n.txt"))[1]
        assert "frame-ancestors 'none'" in direct["content-security-policy"]
        assert headers["etag"] != direct["etag"]
    finally:
        e.close()


def test_public_sibling_frame_needs_no_html_injection_anchor(tmp_path):
    files = {"index.html": SCRIPTY, "bare.html": NO_ANCHOR, "large.html": b"x" * (2**21 + 1)}
    env = Env(tmp_path, files=files)
    try:
        for name in ("bare.html", "large.html"):
            status, headers, data = env.request("GET", f(name), {"Sec-Fetch-Dest": "iframe"})
            assert status == 200 and data == files[name]
            assert "frame-ancestors 'self'" in headers["content-security-policy"]
            assert "frame-ancestors 'none'" in env.request("GET", f(name))[1]["content-security-policy"]
    finally:
        env.close()
