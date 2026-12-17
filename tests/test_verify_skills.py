"""Verification skill set: installer semantics and the bundled checkers on real inputs."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install-verify-skills.py"
SKILLS = ("spec-contract", "verify-web", "verify-functional", "verify-deploy", "evidence-report", "coordinate")
STUB_SCAN = ROOT / "skills" / "verify-functional" / "scripts" / "stub_scan.sh"


def run(*args):
    return subprocess.run([sys.executable, str(INSTALL), *args], capture_output=True, text=True, check=False)


def test_every_skill_has_frontmatter_naming_itself():
    for s in SKILLS:
        text = (ROOT / "skills" / s / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {s}\ndescription: "), s


def test_installs_all_skills_into_all_harnesses_and_is_idempotent(tmp_path):
    first = run("--home", str(tmp_path))
    assert first.returncode == 0, first.stdout + first.stderr
    for d in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills"):
        for s in SKILLS:
            link = tmp_path / d / s
            assert link.is_symlink() and (link / "SKILL.md").is_file()
    again = json.loads(run("--home", str(tmp_path)).stdout)
    assert {row["status"] for row in again["links"].values()} == {"unchanged"}


def test_never_replaces_a_foreign_skill(tmp_path):
    own = tmp_path / ".codex/skills/verify-web"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine")
    r = run("--home", str(tmp_path))
    assert r.returncode == 1
    assert (own / "SKILL.md").read_text() == "mine"
    assert not (tmp_path / ".claude/skills/verify-web").exists()  # all-or-nothing


def test_activation_block_is_managed_and_preserves_user_text(tmp_path):
    agents = tmp_path / ".pi/agent/AGENTS.md"
    agents.parent.mkdir(parents=True)
    agents.write_text("# my rules\n- keep me\n")
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    text = agents.read_text()
    assert text.startswith("# my rules\n- keep me\n")
    assert text.count("<!-- HERDR:VERIFY:START -->") == 1
    assert "~/.pi/agent/skills/evidence-report/SKILL.md" in text


def test_stub_scan_flags_a_stand_in_module_and_passes_clean_code(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "engine.py").write_text("def denoise(mz):\n    return [m for m in mz if m < 100]\n")
    (clean / "tests").mkdir()
    (clean / "tests" / "test_engine.py").write_text("# a mock here is fine, tests are excluded\n")
    assert subprocess.run(["bash", str(STUB_SCAN), str(clean)], capture_output=True).returncode == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "denoise.py").write_text('"""Stub denoise module for Python 3.9"""\ndef denoise(mz):\n    return mz\n')
    r = subprocess.run(["bash", str(STUB_SCAN), str(dirty)], capture_output=True, text=True)
    assert r.returncode == 2
    assert "denoise.py:1" in r.stdout


def test_definition_of_done_is_in_the_contract_and_the_report():
    contract = (ROOT / "skills" / "spec-contract" / "SKILL.md").read_text()
    report = (ROOT / "skills" / "evidence-report" / "SKILL.md").read_text()
    for row in ("| D1 |", "| D2 |", "| D3 |"):
        assert row in contract and row in report
    assert "it compiles, all\n  local tests pass" in contract


def test_skills_guide_rather_than_block():
    for s in SKILLS:
        text = (ROOT / "skills" / s / "SKILL.md").read_text()
        assert "BLOCKED" not in text and "is blocked" not in text and "blocker" not in text, s
    assert "blocker" not in STUB_SCAN.read_text()


def _serve(directory, index_html):
    import http.server
    import threading
    from functools import partial

    (directory / "index.html").write_text(index_html)
    (directory / "healthz").write_text("ok")
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


PROBE = ROOT / "skills" / "verify-deploy" / "scripts" / "probe.sh"
CRAWL = ROOT / "skills" / "verify-web" / "scripts" / "crawl.py"
# A local test cannot present a valid public TLS certificate, so the TLS lines always FAIL here and the
# probe always exits 2. Every other check is asserted on its own PASS/FAIL line.
TLS_FAILS = ("FAIL  TLS: no certificate on", "FAIL  TLS chain does not verify")


def _probe(url, *args, **env):
    import os

    r = subprocess.run(["bash", str(PROBE), url, *args], capture_output=True, text=True, env={**os.environ, **env})
    fails = [x for x in r.stdout.splitlines() if x.startswith("FAIL")]
    return r, [x for x in fails if not x.startswith(TLS_FAILS)]


def test_probe_fails_on_a_default_server_page_and_passes_a_real_one(tmp_path):
    default_dir, real_dir = tmp_path / "default", tmp_path / "real"
    default_dir.mkdir()
    real_dir.mkdir()
    default = _serve(default_dir, "<html><title>HTTP Server Test Page powered by: Rocky Linux</title></html>")
    real = _serve(real_dir, "<html><title>GC-BinBase MCP</title></html>")
    try:
        r, other = _probe(f"http://127.0.0.1:{default.server_address[1]}")
        assert r.returncode == 2 and "DEPLOY PROBE: FAILED" in r.stdout
        assert any("GET / 200 serves the web server's default page" in x for x in other), r.stdout

        r, other = _probe(f"http://127.0.0.1:{real.server_address[1]}")
        assert "PASS  GET / 200" in r.stdout and "PASS  GET /healthz 200" in r.stdout
        # the only failures left are the HTTP->HTTPS redirect (a plain server does not redirect) and TLS
        assert [x for x in other if "HTTP on :80" not in x and not x.startswith("FAIL  DNS")] == [], r.stdout
        assert r.returncode == 2
    finally:
        default.shutdown()
        real.shutdown()


def _handler_server(handler):
    import http.server
    import threading

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_probe_redirect_must_go_to_https_on_the_same_host():
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            targets = {
                "/good": "https://127.0.0.1/",
                "/other-host": "https://evil.example/",
                "/still-http": "http://127.0.0.1/",
            }
            if self.path in targets:
                self.send_response(301)
                self.send_header("Location", targets[self.path])
            elif self.path == "/no-location":
                self.send_response(301)
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        r, other = _probe(base, HTTP_URL=f"{base}/good")
        assert "PASS  HTTP redirects to HTTPS on the same host (301 -> https://127.0.0.1/)" in r.stdout
        assert not any("HTTP on :80" in x for x in other)
        for path in ("/other-host", "/still-http", "/no-location", "/plain-200"):
            r, other = _probe(base, HTTP_URL=f"{base}{path}")
            assert any("HTTP on :80" in x for x in other), (path, r.stdout)
            assert r.returncode == 2
    finally:
        server.shutdown()


def test_probe_mcp_requires_2xx_and_a_jsonrpc_initialize_result():
    import http.server

    init = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "x", "version": "1"}}}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, ctype, body):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(200, "text/plain", "ok")

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            j = json.dumps
            routes = {
                "/json": (200, "application/json", j(init)),
                "/sse": (200, "text/event-stream", "event: message\ndata: " + j(init) + "\n\n"),
                "/text-match": (200, "text/html", "<p>no \"serverInfo\" here, just a mention of serverInfo</p>"),
                "/error-status": (500, "application/json", j(init)),
                "/jsonrpc-error": (200, "application/json", j({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "serverInfo"}})),
                "/wrong-id": (200, "application/json", j({**init, "id": 99})),
                "/wrong-version": (200, "application/json", j({**init, "jsonrpc": "1.0"})),
                "/empty-serverinfo": (200, "application/json", j({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {}}})),
                "/only-version": (200, "application/json", j({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}})),
                "/empty-result": (200, "application/json", j({"jsonrpc": "2.0", "id": 1, "result": {}})),
            }
            self._send(*routes[self.path])

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for path in ("/json", "/sse"):
            r, other = _probe(base, MCP_URL=f"{base}{path}")
            assert f"PASS  MCP initialize {base}{path} (200)" in r.stdout, r.stdout
            assert not any("MCP" in x for x in other)
        for path in ("/text-match", "/wrong-id", "/wrong-version", "/empty-serverinfo", "/only-version", "/error-status", "/jsonrpc-error", "/empty-result"):
            r, other = _probe(base, MCP_URL=f"{base}{path}")
            assert any("FAIL  MCP" in x for x in other), (path, r.stdout)
            assert r.returncode == 2
    finally:
        server.shutdown()


def _scan(*args):
    return subprocess.run(["bash", str(STUB_SCAN), *args], capture_output=True, text=True)


def test_stub_scan_fails_when_nothing_was_scanned_or_a_path_is_unreadable(tmp_path):
    import os

    missing = _scan(str(tmp_path / "nope"))
    assert missing.returncode == 3 and "STUB SCAN: ERROR" in missing.stderr

    empty = tmp_path / "empty"
    empty.mkdir()
    r = _scan(str(empty))
    assert r.returncode == 3 and "no source files were scanned" in r.stderr
    assert "clean" not in r.stdout

    only_tests = tmp_path / "only_tests"
    (only_tests / "tests").mkdir(parents=True)
    (only_tests / "tests" / "test_a.py").write_text("x = 1\n")
    assert _scan(str(only_tests)).returncode == 3

    tree = tmp_path / "tree"
    (tree / "locked").mkdir(parents=True)
    (tree / "ok.py").write_text("x = 1\n")
    (tree / "locked" / "secret.py").write_text("# TODO\n")
    os.chmod(tree / "locked", 0)
    try:
        if os.access(tree / "locked", os.R_OK):
            return  # running as root: permissions cannot be withheld
        r = _scan(str(tree))
        assert r.returncode == 3 and "could not traverse" in r.stderr
        assert "clean" not in r.stdout
    finally:
        os.chmod(tree / "locked", 0o755)

    unreadable_file = tmp_path / "uf"
    unreadable_file.mkdir()
    (unreadable_file / "a.py").write_text("x = 1\n")
    (unreadable_file / "b.py").write_text("x = 2\n")
    os.chmod(unreadable_file / "b.py", 0)
    try:
        r = _scan(str(unreadable_file))
        assert r.returncode == 3 and "grep failed" in r.stderr
    finally:
        os.chmod(unreadable_file / "b.py", 0o644)


def test_stub_scan_clean_reports_how_many_files_it_read(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    r = _scan(str(tmp_path))
    assert r.returncode == 0 and "1 file(s) scanned" in r.stdout


def _load_crawl():
    import importlib.util

    spec = importlib.util.spec_from_file_location("verify_crawl", CRAWL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # must import without Playwright installed
    return mod


# Playwright and Chromium are not in the test venv, so crawl.py's browser loop is not run here; the pure
# helpers that decide the required-route queue, the page cap and the defects are tested directly.
def test_crawl_required_routes_are_always_visited_and_the_cap_only_limits_discovery():
    crawl = _load_crawl()
    required = crawl.required_urls("http://h/", ["/compare", "/batch", "/compare#x"])
    assert required == ["http://h/", "http://h/compare", "http://h/batch", "http://h/compare#x"]
    # explicitly required hash routes keep their fragment
    assert crawl.required_urls("http://h/", ["/#/settings"]) == ["http://h/", "http://h/#/settings"]
    req = set(required)
    seen = {"http://h/", "http://h/x", "http://h/y"}  # already at the cap of 3
    assert crawl.may_visit("http://h/compare", seen, req, 3)  # required: visited despite the cap
    assert not crawl.may_visit("http://h/z", seen, req, 3)  # discovered: skipped, reported as unvisited
    assert not crawl.may_visit("http://h/x", seen, req, 3)  # already seen
    assert crawl.may_visit("http://h/z", {"http://h/"}, req, 3)


def test_crawl_defects_flag_a_blank_phone_viewport():
    crawl = _load_crawl()
    page = dict(url="http://h/p", status=200, phone_status=200, console_errors=[], failed_requests=[], errors=[],
                text_chars=500, phone_text_chars=3)
    assert any("near-empty on the phone viewport" in d for d in crawl.defects([page]))
    page["phone_text_chars"] = 500
    assert crawl.defects([page]) == []


def test_crawl_defects_cover_the_phone_pass():
    crawl = _load_crawl()
    page = dict(url="http://h/p", status=200, phone_status=500, console_errors=["[phone] boom"], failed_requests=[],
                errors=["[phone] screenshot TimeoutError: x"], text_chars=100)
    out = crawl.defects([page])
    assert any("phone status 500" in d for d in out) and any("screenshot" in d for d in out)
    assert any("console error" in d for d in out)


def test_crawl_without_playwright_exits_3_not_a_silent_pass(tmp_path):
    r = subprocess.run([sys.executable, str(CRAWL), "http://127.0.0.1:9/", str(tmp_path / "o")], capture_output=True, text=True)
    if "playwright is not installed" in r.stderr:
        assert r.returncode == 3
    else:  # playwright present: an unreachable site must still be a failure, never exit 0
        assert r.returncode != 0


def test_shared_instruction_file_converges_across_harnesses(tmp_path):
    shared = tmp_path / "shared.md"
    shared.write_text("# mine\n")
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".pi/agent/AGENTS.md"):
        link = tmp_path / rel
        link.parent.mkdir(parents=True)
        link.symlink_to(shared)
    first = json.loads(run("--home", str(tmp_path), "--activate").stdout)
    assert first["ok"]
    after_first = shared.read_text()
    assert after_first.startswith("# mine\n") and after_first.count("<!-- HERDR:VERIFY:START -->") == 1
    again = json.loads(run("--home", str(tmp_path), "--activate").stdout)
    assert {v["status"] for v in again["activation"].values()} == {"unchanged"}, again["activation"]
    assert shared.read_text() == after_first
    for h in (".claude/skills", ".codex/skills", ".pi/agent/skills"):
        assert f"~/{h}/evidence-report/SKILL.md" in after_first, h  # no harness's trigger paths are lost
    assert shared.is_file() and not shared.is_symlink()
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".pi/agent/AGENTS.md"):
        assert (tmp_path / rel).is_symlink()  # the links were not replaced by copies


def test_interfaces_come_from_code_not_guesses(tmp_path):
    contract = (ROOT / "skills" / "spec-contract" / "SKILL.md").read_text()
    assert "## 3. Resolve interfaces from code, not memory" in contract
    assert run("--home", str(tmp_path), "--harness", "claude", "--activate").returncode == 0
    block = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert "Never guess an interface" in block and "install" in block


def test_stub_scan_excludes_js_ts_test_files_but_not_lookalikes(tmp_path):
    (tmp_path / "app.ts").write_text("export const a = 1;\n")
    (tmp_path / "app.test.ts").write_text("// TODO mock here is fine\n")
    (tmp_path / "app.spec.js").write_text("// fake\n")
    (tmp_path / "pkg_test.go").write_text("// stub\n")
    r = _scan(str(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    (tmp_path / "latest_x.py").write_text("# TODO real work\n")
    r = _scan(str(tmp_path))
    assert r.returncode == 2 and "latest_x.py:1" in r.stdout


def test_probe_commit_must_be_a_json_value_not_a_stray_substring():
    import http.server

    sha = "abcdef1234567890abcdef1234567890abcdef12"

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = {
                "/ok/healthz": '{"status":"ok","commit":"abcdef1"}',
                "/nonjson/version": "not json, abcdef1234",
                "/full/healthz": '{"commit":"abcdef1234567890abcdef1234567890abcdef12"}',
                "/bad/healthz": '{"commit":"abcdef1234567890abcdef1234567890abcdef12"}',
                "/short/healthz": '{"commit":"abc"}',
                "/checksum/healthz": '{"artifact_sha256":"abcdef1234567890","commit":"1111111"}',
                "/unrelated/healthz": '{"request_id":"abcdef1","commit":"0000000"}',
            }.get(self.path, "{}").encode()
            self.send_response(500 if self.path.startswith("/bad/") else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        r, other = _probe(f"{base}/full", sha)
        assert "PASS  commit (matched on 40-char prefix)" in r.stdout, r.stdout
        for bad_sha in ("abc12", "zzzzzzzz"):  # under 7 chars, not hex
            r, other = _probe(f"{base}/ok", bad_sha)
            assert any("not at least 7 hex" in x for x in other), r.stdout
        r, other = _probe(f"{base}/ok", sha)
        assert "PASS  commit (matched on 7-char prefix)" in r.stdout, r.stdout
        for prefix in ("/short", "/missing", "/nonjson", "/unrelated", "/bad", "/checksum"):  # /bad serves a 500 (no evidence); the rest are too short, absent, unrelated or non-JSON
            r, other = _probe(f"{base}{prefix}", sha)
            assert any(x.startswith("FAIL  commit ") for x in other), (prefix, r.stdout)
    finally:
        server.shutdown()


def test_probe_route_must_end_on_the_same_host():
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path in ("/hop", "/other"):
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_address[1]}/landed" if self.path == "/hop" else "/landed")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(body)

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        r, other = _probe(base, "", "/hop", "/other", "/dir/")
        assert any(x.startswith("FAIL  route /hop: redirected to http://localhost:") for x in other), r.stdout
        assert any(x.startswith("FAIL  route /other: redirected to ") and x.endswith("/landed") for x in other), r.stdout
        assert not any("route /healthz" in x for x in other)
        assert "PASS  GET /healthz 200" in r.stdout
        assert "PASS  GET /dir/ 200" in r.stdout  # same path passes
    finally:
        server.shutdown()


def test_installer_subset_keeps_paths_of_other_linked_harnesses_in_a_shared_file(tmp_path):
    shared = tmp_path / "shared.md"
    shared.write_text("")
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md"):
        (tmp_path / rel).parent.mkdir(parents=True)
        (tmp_path / rel).symlink_to(shared)
    assert run("--home", str(tmp_path), "--harness", "claude", "--harness", "codex", "--activate").returncode == 0
    both = shared.read_text()
    assert "~/.codex/skills/" in both and "~/.claude/skills/" in both
    assert run("--home", str(tmp_path), "--harness", "codex", "--activate").returncode == 0
    assert shared.read_text() == both  # a subset rerun keeps the linked harness's paths and converges


def test_remote_stub_scan_docs_pass_the_directory_after_double_dash():
    doc = (ROOT / "skills" / "verify-deploy" / "SKILL.md").read_text()
    assert "'bash -s --'" in doc and "'bash -s'" not in doc
    assert "'bash -s --'" in STUB_SCAN.read_text()


def test_crawl_flags_a_required_route_that_lands_elsewhere():
    crawl = _load_crawl()
    assert not crawl.landing_mismatch("http://h/compare", "http://h/compare/")
    assert crawl.landing_mismatch("http://h/#/settings", "http://h/")
    assert crawl.landing_mismatch("http://h/compare", "http://h/login")
    assert crawl.landing_mismatch("http://h/compare", "https://h/compare")
    assert crawl.landing_mismatch("http://h/compare", "http://other/compare")


def test_stub_scan_placeholder_attribute_is_exempt_but_not_other_markers_on_the_line(tmp_path):
    (tmp_path / "ok.html").write_text('<input placeholder="Search">\n')
    assert _scan(str(tmp_path)).returncode == 0
    (tmp_path / "bad.html").write_text('<input placeholder="Search"> <!-- TODO real search -->\n')
    r = _scan(str(tmp_path))
    assert r.returncode == 2 and "bad.html:1" in r.stdout and "ok.html" not in r.stdout


def test_crawl_hash_routes_are_distinguished_and_off_origin_landings_are_defects():
    crawl = _load_crawl()
    assert crawl.landing_mismatch("http://h/#/settings", "http://h/#/login")
    assert not crawl.landing_mismatch("http://h/#/settings", "http://h/#/settings")
    page = dict(url="http://h/out", final_url="http://elsewhere/x", status=200, phone_status=200, console_errors=[],
                failed_requests=[], errors=[], text_chars=500, phone_text_chars=500)
    assert any("another origin" in d for d in crawl.defects([page]))


def test_probe_works_for_a_service_under_a_path_prefix():
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            ok = self.path in ("/svc/healthz", "/svc/", "/svc/docs")
            body = b"ok"
            self.send_response(200 if ok else 404)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(body)

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}/svc"
    try:
        r, other = _probe(base + "/", "", "/docs")
        assert "PASS  GET /healthz 200" in r.stdout and "PASS  GET /docs 200" in r.stdout, r.stdout
        assert not any("route " in x for x in other)
    finally:
        server.shutdown()


def test_stub_scan_handles_colons_in_directory_and_file_names(tmp_path):
    d = tmp_path / "a:b"
    d.mkdir()
    (d / "x:y.py").write_text("# TODO real work\n")
    r = _scan(str(d))
    assert r.returncode == 2 and "x:y.py:1:" in r.stdout, r.stdout + r.stderr
    (d / "x:y.py").write_text("x = 1\n")
    assert _scan(str(d)).returncode == 0


def test_probe_times_out_on_a_hanging_server():
    import http.server
    import threading
    import time

    release = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            release.wait(30)

        do_POST = do_GET

    server = _handler_server(H)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        t = time.time()
        r, other = _probe(base, MCP_URL=f"{base}/mcp", PROBE_MAX_TIME="1")
        assert time.time() - t < 25, "probe hung on a server that never answers"
        assert r.returncode == 2 and "DEPLOY PROBE: FAILED" in r.stdout
        assert any("FAIL  MCP" in x for x in other)
    finally:
        release.set()
        server.shutdown()


def test_crawl_defects_flag_a_phone_only_cross_origin_landing():
    crawl = _load_crawl()
    page = dict(url="http://h/p", final_url="http://h/p", phone_final_url="http://elsewhere/", status=200, phone_status=200,
                console_errors=[], failed_requests=[], errors=[], text_chars=500, phone_text_chars=500)
    assert any("another origin (phone)" in d for d in crawl.defects([page]))


def test_stub_scan_placeholder_strip_does_not_rewrite_the_reported_path(tmp_path):
    name = 'placeholder="a".html'
    (tmp_path / name).write_text("<!-- TODO real work -->\n")
    r = _scan(str(tmp_path))
    assert r.returncode == 2 and f"/{name}:1:" in r.stdout, r.stdout


def test_probe_route_fails_when_the_transfer_fails():
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():  # promises 100 bytes, sends 2, then closes: curl exits 18 while the status line said 200
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(4096)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\nok")
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        r, other = _probe(f"http://127.0.0.1:{port}")
        assert any("GET /healthz: curl failed" in x for x in other), r.stdout
        assert not any("PASS  GET /healthz" in x for x in r.stdout.splitlines())
    finally:
        srv.close()


def test_installer_shared_skill_directory_is_linked_once(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/skills").mkdir()
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/skills").symlink_to(tmp_path / ".claude/skills")
    first = run("--home", str(tmp_path), "--harness", "claude", "--harness", "codex")
    assert first.returncode == 0, first.stdout + first.stderr
    out = json.loads(first.stdout)
    assert out["links"]["claude/verify-web"]["status"] == "installed"
    assert out["links"]["codex/verify-web"]["status"].startswith("shared with claude/")
    assert (tmp_path / ".claude/skills/verify-web/SKILL.md").is_file()
    again = json.loads(run("--home", str(tmp_path), "--harness", "claude", "--harness", "codex").stdout)
    assert {v["status"] for k, v in again["links"].items() if k.startswith("claude/")} == {"unchanged"}


def test_stub_scan_placeholder_exemption_is_for_markup_only(tmp_path):
    (tmp_path / "svc.py").write_text('placeholder="TODO" # assigned in real code\n')
    r = _scan(str(tmp_path))
    assert r.returncode == 2 and "svc.py:1:" in r.stdout, r.stdout


def test_probe_tls_check_is_bounded_by_the_deadline():
    import socket
    import time

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    held = []
    import threading

    def serve():
        while True:
            try:
                held.append(srv.accept()[0])  # accept and never speak: the TLS handshake hangs
            except OSError:
                return

    threading.Thread(target=serve, daemon=True).start()
    try:
        t = time.time()
        r, other = _probe("http://127.0.0.1:9", PROBE_MAX_TIME="2", PROBE_TLS_PORT=str(srv.getsockname()[1]))
        assert time.time() - t < 40, "probe hung in the TLS check"
        assert "FAIL  TLS: no certificate on" in r.stdout
    finally:
        srv.close()
        for c in held:
            c.close()


def test_block_carries_the_unstuck_guidance_each_line_one_rule_and_action(tmp_path):
    assert run("--home", str(tmp_path), "--harness", "codex", "--activate").returncode == 0
    block = (tmp_path / ".codex" / "AGENTS.md").read_text()
    for needle in ("- Waiting: never sleep-and-poll", "run_in_background + one Monitor `until <check>; do sleep 5; done`",
                   "`gh pr checks <n> --watch --fail-fast`", "`gh run watch --exit-status`", "exit 8 means pending",
                   "- Denied: if a tool call is denied or blocked, do not retry a variant",
                   "- SSH: fleet ssh is `ssh -o BatchMode=yes <host> ...`", "`herdr-eng doctor ssh <host>`",
                   "never search ~/.ssh, vaults or key paths", "never add or replace a host key",
                   "report the fingerprint", "- Help first:", "`herdr-eng <sub> --help`",
                   "- Repetition:", "never a third identical call", "- Owner questions:", "take the\n  safe default",
                   "- Secrets:", "~/.config/herdr-engineering/secrets/<NAME>", "`herdr-eng secret run --env VAR=NAME -- cmd`",
                   "`herdr-eng secret path NAME`", "never print, cat or paste a value"):
        assert needle in block, needle
    assert len(block.splitlines()) < 60  # the block stays short


def test_unstuck_block_in_a_shared_file_is_written_once_and_converges_across_subsets(tmp_path):
    shared = tmp_path / "shared.md"
    shared.write_text("owner notes\n")
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".config/opencode/AGENTS.md"):
        (tmp_path / rel).parent.mkdir(parents=True)
        (tmp_path / rel).symlink_to(shared)
    assert run("--home", str(tmp_path), "--activate").returncode == 0
    first = shared.read_text()
    assert first.startswith("owner notes") and first.count("HERDR:VERIFY:START") == 1
    for marker in ("- Waiting: never sleep-and-poll", "- Denied:", "- SSH:", "- Repetition:", "- Secrets:"):
        assert first.count(marker) == 1, marker
    assert "~/.opencode" not in first and "~/.config/opencode/skills/" in first
    for subset in (["claude"], ["codex", "opencode"], ["opencode"]):
        args = [a for h in subset for a in ("--harness", h)]
        assert run("--home", str(tmp_path), *args, "--activate").returncode == 0
        assert shared.read_text() == first  # nothing dropped, nothing duplicated
    assert run("--home", str(tmp_path), "--activate").returncode == 0
    assert shared.read_text() == first


def test_stale_block_in_a_shared_file_is_replaced_in_place_not_appended(tmp_path):
    shared = tmp_path / "shared.md"
    shared.write_text("top\n\n<!-- HERDR:VERIFY:START -->\nold block without the unstuck rules\n<!-- HERDR:VERIFY:END -->\n\nbottom\n")
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md"):
        (tmp_path / rel).parent.mkdir(parents=True)
        (tmp_path / rel).symlink_to(shared)
    assert run("--home", str(tmp_path), "--harness", "claude", "--harness", "codex", "--activate").returncode == 0
    text = shared.read_text()
    assert text.startswith("top\n\n") and text.endswith("\n\nbottom\n")
    assert text.count("HERDR:VERIFY:START") == 1 and text.count("- Waiting:") == 1 and "old block" not in text


def test_crawl_discovered_link_redirecting_elsewhere_is_a_defect_but_trailing_slash_is_not():
    crawl = _load_crawl()
    base = dict(status=200, phone_status=200, console_errors=[], failed_requests=[], errors=[], text_chars=500,
                phone_text_chars=500)
    a, b = "http://h/a", "http://h/b"
    bad = dict(base, url=a, final_url="http://h/login", redirects=[
        dict(viewport="desktop", url=a, final_url="http://h/login", mismatch=crawl.landing_mismatch(a, "http://h/login"))])
    ok = dict(base, url=b, final_url="http://h/b/", redirects=[
        dict(viewport="desktop", url=b, final_url="http://h/b/", mismatch=crawl.landing_mismatch(b, "http://h/b/"))])
    assert any("redirected to a different page" in d and "/login" in d for d in crawl.defects([bad]))
    assert crawl.defects([ok]) == []


def test_redirect_defect_exempts_the_start_page_and_leaves_other_origins_to_the_origin_check():
    crawl = _load_crawl()
    start = "http://h/"
    assert crawl.redirect_defect("http://h/a", "http://h/login", start)  # discovered link lands elsewhere
    assert not crawl.redirect_defect("http://h/b", "http://h/b/", start)  # canonical slash is fine
    assert not crawl.redirect_defect(start, "http://h/login", start)  # the start page may redirect
    for typed in ("http://h", "http://H/#/home", "http://h/#top"):  # START as typed vs the browser's href
        assert not crawl.redirect_defect("http://h/", "http://h/login", typed), typed
    assert not crawl.redirect_defect("http://h/c", "http://sso.other/login", start)  # origin check reports it once
    page = dict(url="http://h/c", final_url="http://sso.other/login", status=200, phone_status=200, console_errors=[],
                errors=[], failed_requests=[], text_chars=500, phone_text_chars=500,
                redirects=[dict(viewport="desktop", url="http://h/c", final_url="http://sso.other/login",
                                mismatch=crawl.redirect_defect("http://h/c", "http://sso.other/login", start))])
    assert len(crawl.defects([page])) == 1


# Screenwright is the standard tool for every screen/UI review (owner decision 2026-12-11). The routing is
# text in skills and managed defaults, so these tests pin it. Every `sw` command a skill documents was run
# against the Screenwright CLI source (packages/cli/src); add a command here only after doing the same.
SW_COMMANDS = {"doctor", "test", "verify", "report", "review", "review open", "review wait", "review stop",
               "review init", "review capture", "review auto", "web before-after"}
SW_GROUPS = {"review", "web"}  # commands with subcommands: a following word is always checked as a subcommand


def _documented_sw_commands(text):
    import re
    found = set()
    for m in re.finditer(r'(?:"\$SW"|`sw) ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?', text):
        cmd, sub = m.group(1), m.group(2)
        found.add(f"{cmd} {sub}" if sub and cmd in SW_GROUPS else cmd)
    return found


def test_verify_web_routes_screen_review_to_screenwright():
    text = (ROOT / "skills" / "verify-web" / "SKILL.md").read_text()
    for needle in ("Screenwright is the standard tool for every screen/UI review", "screenwright-review",
                   '"$SW" doctor', '"$SW" test --app site.app.yaml --viewport mobile,tablet,desktop',
                   '"$SW" verify --run', '"$SW" review --before', '"$SW" review open --mode compare',
                   "scripts/install-screenwright.sh", "curl -s URL | head` is not verification",
                   "Look at the screenshots yourself", "`not_verified`"):
        assert needle in text, needle
    assert "3 `blocked`" in text and "4 `not_verified`" in text  # exit codes reported honestly
    for platform in ("Android", "Linux Qt/GTK", "watchOS"):  # never claimed as verified
        row = next(line for line in text.splitlines() if line.startswith(f"| {platform}"))
        assert "| verified" not in row, row


def test_every_documented_sw_command_is_a_real_screenwright_command():
    for name in ("verify-web", "evidence-report", "spec-contract", "verify-deploy", "herdr-open"):
        text = (ROOT / "skills" / name / "SKILL.md").read_text()
        unknown = _documented_sw_commands(text) - SW_COMMANDS
        assert not unknown, (name, unknown)
    assert _documented_sw_commands((ROOT / "skills" / "verify-web" / "SKILL.md").read_text()) >= {"doctor", "test", "verify", "review open"}
    assert _documented_sw_commands('`sw review bogus` and "$SW" web capture-all') == {"review bogus", "web capture-all"}


def test_missing_screenwright_is_installed_by_the_repo_script_not_skipped():
    text = (ROOT / "skills" / "verify-web" / "SKILL.md").read_text()
    assert '[ -x "$SW" ] || bash "$SK/../../scripts/install-screenwright.sh"' in text
    assert (ROOT / "scripts" / "install-screenwright.sh").is_file()  # the path the skill resolves to


def test_crawl_takes_no_screenshots_screenwright_does():
    src = CRAWL.read_text()
    assert ".screenshot(" not in src and ".png" not in src
    assert "Screenwright" in src


def test_evidence_skills_name_the_screenwright_bundle():
    for name in ("evidence-report", "spec-contract"):
        text = (ROOT / "skills" / name / "SKILL.md").read_text()
        assert "Screenwright" in text and ("sw verify" in text or "sw review" in text), name
    report = (ROOT / "skills" / "evidence-report" / "SKILL.md").read_text()
    assert "`run.json` status" in report and "`sw verify --run <run-dir>`" in report


def test_managed_defaults_route_screen_review_to_screenwright(tmp_path):
    assert run("--home", str(tmp_path), "--harness", "claude", "--activate").returncode == 0
    block = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert block.count("Screenwright") == 1 and "`screenwright-review`" in block and "`sw` CLI" in block
    assert "Crawl it, screenshot it" not in block and "`curl | head` is not a check" in block
    from herdr_engineering import workflow_hooks
    reminder = workflow_hooks.REMINDER
    assert reminder.count("Screenwright") == 1 and "`screenwright-review` skill" in reminder
    assert "scripts/install-screenwright.sh" in reminder


def test_block_points_every_harness_at_the_coordinate_skill(tmp_path):
    assert run("--home", str(tmp_path), "--harness", "claude", "--activate").returncode == 0
    block = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert "- Coordinate: before starting work, before every push" in block
    assert '"~/.claude/skills/coordinate/SKILL.md"' in block
    assert "`herdr agent list`" in block and "merge main before pushing" in block


def test_coordinate_skill_names_the_documented_checks():
    text = (ROOT / "skills" / "coordinate" / "SKILL.md").read_text()
    for needle in ("herdr agent list", "herdr agent read <pane_id> --source recent --lines 80",
                   'herdr agent rename "$HERDR_PANE_ID"', "gh pr list -R <owner>/<repo> --state open --search",
                   "git log --oneline origin/main -30 -- ", "git worktree list", "git merge origin/main",
                   "gh pr checks <n> --watch --fail-fast", "gh pr merge <n> --auto --squash", "mode: on",
                   "herdr-eng ship --wip"):
        assert needle in text, needle
    assert "rebase" in text and "never rebase a pushed branch" in text
