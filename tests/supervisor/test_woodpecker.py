"""Woodpecker log reads for a failing step, against a real local HTTP server that speaks the Woodpecker REST shape.
The token comes from a tmp_path file; no mocks. The server records every request so the tests can prove the token is
sent only to the configured origin and never shows up in what the reader returns."""

from __future__ import annotations

import base64
import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from herdr_engineering.supervisor.woodpecker import (
    WoodpeckerLogReader,
    parse_target_url,
)

TOKEN = "wp-secret-token-0123456789"


class Site:
    """A tiny Woodpecker: pipeline 2630 of repo 120 with workflows pid 1..7 (ids 9001..9007)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self.log_lines = ["collecting tests", "FAILED tests/test_x.py::test_y - assert 1 == 2",
                          "=== 1 failed, 3 passed in 1.2s ==="]
        self.status = 200

        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # silence
                return

            def do_GET(self) -> None:
                site.requests.append((self.path, self.headers.get("Authorization")))
                if site.status != 200:
                    self.send_response(site.status)
                    self.end_headers()
                    return
                if self.path == "/api/repos/120/pipelines/2630":
                    body: object = {"id": 5, "number": 2630, "workflows": [
                        {"id": 9000 + pid, "pid": pid, "name": f"wf{pid}", "state": "failure" if pid == 7 else "success",
                         "children": [{"id": 100 * pid, "pid": 1, "name": "clone", "state": "success"},
                                      {"id": 100 * pid + 1, "pid": 2, "name": "run-tests",
                                       "state": "failure" if pid == 7 else "success"}]}
                        for pid in range(1, 8)]}
                elif self.path == "/api/repos/120/logs/2630/701":
                    body = [{"id": i, "line": i, "data": base64.b64encode(t.encode()).decode()}
                            for i, t in enumerate(site.log_lines)]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site() -> Iterator[Site]:
    s = Site()
    yield s
    s.close()


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n")
    return path


def reader(site: Site, token_file: Path, **kw) -> WoodpeckerLogReader:
    return WoodpeckerLogReader(token_file, allowed_origins=frozenset({site.origin}), allow_loopback_http=True, **kw)


def test_parse_target_url_takes_repo_id_pipeline_and_workflow_pid() -> None:
    ref = parse_target_url("https://ci.metabolomics.us/repos/120/pipeline/2630/7")
    assert ref is not None
    assert (ref.origin, ref.repo_id, ref.number, ref.workflow_pid) == ("https://ci.metabolomics.us", 120, 2630, 7)
    bare = parse_target_url("https://ci.metabolomics.us/repos/120/pipeline/2630")
    assert bare is not None and bare.workflow_pid is None
    assert parse_target_url("https://example.com/not-a-pipeline") is None
    assert parse_target_url(None) is None


def test_reads_the_failing_step_log_of_the_workflow_named_by_pid(site: Site, token_file: Path) -> None:
    evidence = reader(site, token_file).tail(f"{site.origin}/repos/120/pipeline/2630/7")
    assert evidence is not None and not evidence.unreachable
    assert evidence.step == "run-tests"
    assert evidence.tail[-1] == "=== 1 failed, 3 passed in 1.2s ==="
    assert evidence.log_url == f"{site.origin}/repos/120/pipeline/2630/7"
    # the log was requested for step id 701 = workflow pid 7, child 1: the id of the workflow (9007) was not used
    assert ("/api/repos/120/logs/2630/701", f"Bearer {TOKEN}") in site.requests


def test_token_is_sent_only_to_the_allowed_origin_and_never_returned(site: Site, token_file: Path) -> None:
    site.log_lines = [f"env dump token={TOKEN}", f"Authorization: Bearer {TOKEN}", "FAILED x", "1 failed, 1 passed in 2s"]
    r = reader(site, token_file)
    evidence = r.tail(f"{site.origin}/repos/120/pipeline/2630/7")
    assert evidence is not None
    assert TOKEN not in json.dumps([evidence.step, list(evidence.tail), evidence.log_url])
    before = len(site.requests)
    assert r.tail("http://127.0.0.1:9/repos/120/pipeline/2630/7") is None  # another origin: refused, no request at all
    assert len(site.requests) == before


def test_missing_token_file_reads_nothing(site: Site, tmp_path: Path) -> None:
    r = reader(site, tmp_path / "absent")
    assert r.tail(f"{site.origin}/repos/120/pipeline/2630/7") is None
    assert site.requests == []


def test_unknown_workflow_or_denied_read_is_none_not_unreachable(site: Site, token_file: Path) -> None:
    r = reader(site, token_file)
    assert r.tail(f"{site.origin}/repos/120/pipeline/2630/99") is None
    site.status = 403
    assert r.tail(f"{site.origin}/repos/120/pipeline/2630/7") is None
    assert not r.down


def test_unreachable_server_is_reported_distinctly_and_short_circuits(tmp_path: Path, token_file: Path) -> None:
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    r = WoodpeckerLogReader(token_file, allowed_origins=frozenset({origin}), allow_loopback_http=True, timeout_s=2.0)
    first = r.tail(f"{origin}/repos/120/pipeline/2630/7")
    assert first is not None and first.unreachable and first.tail == ()
    assert r.down
    second = r.tail(f"{origin}/repos/120/pipeline/2630/7")
    assert second is not None and second.unreachable


def test_http_is_refused_for_a_non_loopback_origin(token_file: Path) -> None:
    r = WoodpeckerLogReader(token_file, allowed_origins=frozenset({"http://ci.example.org"}))
    assert r.tail("http://ci.example.org/repos/1/pipeline/1/1") is None
