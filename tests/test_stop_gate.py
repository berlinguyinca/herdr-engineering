"""The STOP host client against a real HTTP server: only an exact "released" reply allows."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from herdr_engineering.stop_gate import StopGate
from tests.stop_plane import KEY, REFUSING, stop_plane, write_host


def test_no_settings_file_makes_no_request(tmp_path):
    assert StopGate("handoff-controller", tmp_path).refusal() is None


@pytest.mark.parametrize("mode", ["stopped", "down", "bad"])
def test_off_makes_no_request(tmp_path, mode):
    with stop_plane(tmp_path, mode, setting="off") as plane:
        assert StopGate("handoff-controller", tmp_path).refusal() is None
    assert plane.requests == []


def test_released_allows_and_says_who_asks(tmp_path):
    with stop_plane(tmp_path) as plane:
        gate = StopGate("supervisor-dispatch", tmp_path)
        assert gate.refusal() is None and gate.refusal() is None
    assert len(plane.requests) == 2  # never cached
    sent = {k.lower(): v for k, v in plane.requests[0].items()}
    assert sent["x-api-key"] == KEY
    assert sent["x-herdr-launcher"] == "supervisor-dispatch"
    assert sent["x-herdr-host"] == "test-host"


@pytest.mark.parametrize("mode", REFUSING)
def test_stop_server_down_and_bad_reply_refuse(tmp_path, mode):
    with stop_plane(tmp_path, mode):
        why = StopGate("pi-rollout", tmp_path).refusal()
    assert why and "nothing was started" in why and KEY not in why


def test_release_does_not_revive_older_work(tmp_path):
    with stop_plane(tmp_path) as plane:
        gate, late = StopGate("collab-spawn", tmp_path), StopGate("collab-spawn", tmp_path)
        assert gate.refusal() is None and late.refusal() is None
        plane.mode = "stopped"
        plane.generation = 2
        assert "engaged" in gate.refusal()
        plane.mode, plane.generation = "allow", 3
        assert gate.refusal()  # refused once, refused for good
        assert "was used since" in late.refusal()  # never saw the STOP itself
        assert StopGate("collab-spawn", tmp_path).refusal() is None  # new work


@pytest.mark.parametrize("reply", [
    (200, b"not json"), (200, b"[]"), (200, b'{"stopped": false}'),
    (200, b'{"stopped": false, "generation": 1.0}'), (200, b'{"stopped": false, "generation": true}'),
    (200, b'{"stopped": 0, "generation": 1}'), (201, b'{"stopped": false, "generation": 1}'),
    (302, b""), (403, b'{"stopped": false, "generation": 1}'), (503, b'{"stopped": false, "generation": 1}'),
])
def test_only_a_200_with_the_exact_shape_allows(tmp_path, reply):
    status, body = reply

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        write_host(tmp_path, f"http://127.0.0.1:{server.server_port}")
        assert StopGate("fleet-watch", tmp_path).refusal()
    finally:
        server.shutdown()
        server.server_close()


def test_a_server_that_does_not_answer_is_given_two_seconds(tmp_path):
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            release.wait(30)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        write_host(tmp_path, f"http://127.0.0.1:{server.server_port}")
        start = time.monotonic()
        assert StopGate("handoff-controller", tmp_path).refusal()
        assert 1.5 < time.monotonic() - start < 10
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("settings", [
    "not json", "[]", "{}", '{"stop_gate": "requird"}', '{"stop_gate": false}',
    '{"stop_gate": "required"}', '{"stop_gate": "required", "key_file": "~/missing.key"}',
])
def test_settings_that_cannot_be_obeyed_refuse(tmp_path, settings):
    with stop_plane(tmp_path) as plane:
        (tmp_path / ".config/herdr-engineering/stop-gate.json").write_text(settings)
        assert StopGate("handoff-controller", tmp_path).refusal()
    assert plane.requests == []


def test_a_key_others_can_read_is_not_used(tmp_path):
    with stop_plane(tmp_path) as plane:
        (tmp_path / ".config/herdr-engineering/stop-read.key").chmod(0o644)
        assert "0600" in StopGate("handoff-controller", tmp_path).refusal()
    assert plane.requests == []


def test_required_without_a_control_plane_url_refuses(tmp_path):
    with stop_plane(tmp_path):
        (tmp_path / ".config/herdr-engineering/host.json").write_text(json.dumps({}))
        assert "URL" in StopGate("handoff-controller", tmp_path).refusal()
