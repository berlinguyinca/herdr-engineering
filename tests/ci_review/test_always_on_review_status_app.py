"""status_app: always-on-review.py posts its statuses as a GitHub App installation, failing closed.

Real dependencies only: a real RSA key made by openssl (the JWT signature is verified with the matching public key),
and a real local HTTP server that implements the three GitHub endpoints involved. No gh and no network.
"""
from __future__ import annotations

import base64
import http.server
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/ci-review/always-on-review.py"
REPO = "acme/widget"
SHA = "a" * 40

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


def load():
    spec = importlib.util.spec_from_file_location("always_on_review_status_app", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["always_on_review_status_app"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def keys(tmp_path):
    priv, pub = tmp_path / "app.pem", tmp_path / "app.pub"
    subprocess.run(["openssl", "genrsa", "-out", str(priv), "2048"], check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True)
    return priv, pub


class FakeGitHub:
    """Serves the App endpoints on loopback; `installed`/`granted` switch the failure modes."""

    def __init__(self):
        self.requests: list[dict] = []
        self.installed, self.granted, self.expires_in = True, "write", 3600
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                outer.requests.append({"method": self.command, "path": self.path, "body": body,
                                       "auth": self.headers.get("Authorization", "")})
                code, out = 200, {}
                if self.path.endswith("/installation"):
                    code, out = (200, {"id": 77}) if outer.installed else (404, {"message": "Not Found"})
                elif self.path == "/app/installations/77/access_tokens":
                    exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + outer.expires_in))
                    out = {"token": "ghs_" + "x" * 30, "expires_at": exp, "permissions": {"statuses": outer.granted}}
                    code = 201
                elif "/statuses/" in self.path:
                    code = 201
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _go

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def api():
    g = FakeGitHub()
    yield g
    g.close()


def _decision(m):
    return m.Decision("failure", "one blocking finding", (), (), (), (), "x", None)


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------- config ----------------

def _cfg(tmp_path, text: str):
    p = tmp_path / "cfg.yaml"
    p.write_text(text)
    return str(p)


def test_config_absent_means_gh_login(tmp_path):
    m = load()
    cfg = m.load_config(_cfg(tmp_path, "post: false\n"))
    assert cfg["status_app"] is None and m.status_app_from(cfg) is None


def test_config_accepts_a_valid_block(tmp_path):
    m = load()
    cfg = m.load_config(_cfg(tmp_path, "status_app:\n  app_id: 5532935\n  private_key_file: ~/k.pem\n"))
    app = m.status_app_from(cfg)
    assert app.app_id == 5532935 and app.key_file == Path("~/k.pem").expanduser()


@pytest.mark.parametrize("block", [
    "status_app: {app_id: 1}",
    "status_app: {private_key_file: /k.pem}",
    "status_app: {app_id: '5', private_key_file: /k.pem}",
    "status_app: {app_id: true, private_key_file: /k.pem}",
    "status_app: {app_id: 0, private_key_file: /k.pem}",
    "status_app: {app_id: 1, private_key_file: ''}",
    "status_app: {app_id: 1, private_key_file: 3}",
    "status_app: {app_id: 1, private_key_file: /k.pem, extra: 1}",
])
def test_config_refuses_bad_values(tmp_path, block):
    m = load()
    with pytest.raises(m.Refused):
        m.load_config(_cfg(tmp_path, block + "\n"))


# ---------------- JWT ----------------

def test_jwt_is_rs256_with_backdated_iat_and_a_valid_signature(keys, tmp_path):
    m = load()
    priv, pub = keys
    app = m.StatusApp(5532935, str(priv))
    now = 1_800_000_000
    head, claims, sig = app.jwt(now).split(".")
    assert json.loads(_b64d(head)) == {"alg": "RS256", "typ": "JWT"}
    c = json.loads(_b64d(claims))
    assert c["iss"] == 5532935 and c["iat"] == now - 60 and c["exp"] - c["iat"] <= 600
    sigfile = tmp_path / "sig"
    sigfile.write_bytes(_b64d(sig))
    verify = ["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sigfile)]
    assert subprocess.run(verify, input=f"{head}.{claims}".encode(), capture_output=True).returncode == 0
    assert subprocess.run(verify, input=f"{head}.{claims}x".encode(), capture_output=True).returncode != 0


def test_jwt_with_a_missing_or_bad_key_is_refused(tmp_path):
    m = load()
    with pytest.raises(m.ReviewFailed, match="status_app"):
        m.StatusApp(1, str(tmp_path / "nope.pem")).jwt()
    junk = tmp_path / "junk.pem"
    junk.write_text("-----BEGIN PRIVATE KEY-----\nnot a key\n")
    with pytest.raises(m.ReviewFailed, match="status_app"):
        m.StatusApp(1, str(junk)).jwt()


# ---------------- posting ----------------

def test_status_is_posted_with_a_scoped_installation_token(keys, api):
    m = load()
    app = m.StatusApp(5532935, str(keys[0]), api.url)
    m.post_status(m.ai.Gh(dry_run=False), REPO, SHA, "Opus agent review", _decision(m), None, app)
    inst, mint, post = api.requests
    assert (inst["method"], inst["path"]) == ("GET", "/repos/acme/widget/installation")
    assert inst["auth"].startswith("Bearer ") and inst["auth"].count(".") == 2
    assert (mint["method"], mint["path"]) == ("POST", "/app/installations/77/access_tokens")
    assert mint["body"] == {"permissions": {"statuses": "write"}, "repositories": ["widget"]}
    assert post["path"] == f"/repos/acme/widget/statuses/{SHA}" and post["auth"] == "Bearer ghs_" + "x" * 30
    assert post["body"]["state"] == "failure" and post["body"]["context"] == "Opus agent review"


def test_token_is_cached_until_five_minutes_before_expiry(keys, api):
    m = load()
    app = m.StatusApp(1, str(keys[0]), api.url)
    now = time.time()
    app.token(REPO, now)
    app.token(REPO, now + 3000)                                   # still > 5 min left: cached
    assert [r["path"] for r in api.requests] == ["/repos/acme/widget/installation",
                                                 "/app/installations/77/access_tokens"]
    app.token(REPO, now + 3400)                                   # < 5 min left: a new token, installation id reused
    assert [r["path"] for r in api.requests][2:] == ["/app/installations/77/access_tokens"]


def test_dry_run_mints_nothing_and_posts_nothing(keys, api):
    m = load()
    app = m.StatusApp(1, str(keys[0]), api.url)
    gh = m.ai.Gh(dry_run=True)
    m.post_status(gh, REPO, SHA, "Opus agent review", _decision(m), None, app)
    assert api.requests == [] and gh.posted[0]["dry_run"]


def test_no_app_keeps_using_the_gh_login(api):
    m = load()
    gh = m.ai.Gh(dry_run=True)
    m.post_status(gh, REPO, SHA, "Opus agent review", _decision(m))
    assert gh.posted[0]["path"] == f"repos/{REPO}/statuses/{SHA}" and api.requests == []


# ---------------- fail closed ----------------

class ForbiddenGh:
    """The gh login must not be used for the status: any write is a test failure."""
    dry_run = False
    posted: list = []

    def write(self, *a, **k):
        raise AssertionError("fell back to the gh login")


def _no_installation(m, keys, api):
    api.installed = False
    return m.StatusApp(1, str(keys[0]), api.url)


def _permission_missing(m, keys, api):
    api.granted = "read"
    return m.StatusApp(1, str(keys[0]), api.url)


def _network_down(m, keys, api):
    return m.StatusApp(1, str(keys[0]), "http://127.0.0.1:9")


def _no_key(m, keys, api):
    return m.StatusApp(1, str(keys[0]) + ".missing", api.url)


@pytest.mark.parametrize("make", [_no_installation, _permission_missing, _network_down, _no_key])
def test_failures_never_fall_back_to_the_gh_login(keys, api, make):
    m = load()
    app = make(m, keys, api)
    with pytest.raises(m.ReviewFailed, match="status_app"):
        m.post_status(ForbiddenGh(), REPO, SHA, "Opus agent review", _decision(m), None, app)
    assert not any("/statuses/" in r["path"] for r in api.requests)
