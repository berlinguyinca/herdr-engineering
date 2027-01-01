"""A real HTTP server answering the STOP route, and the host files that point a launcher at it."""

from __future__ import annotations

import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

KEY = "stop-reader-key"
#: The three replies every launcher must treat the same way: start nothing.
REFUSING = ("stopped", "down", "bad")


class Plane:
    """``mode``: allow | stopped | bad. ``down`` is a closed port. ``after`` switches the mode once that many
    requests were answered, for STOP engaged in the middle of a batch."""

    def __init__(self) -> None:
        self.mode, self.generation, self.after = "allow", 1, None
        self.requests: list[dict] = []

    def reply(self, headers) -> bytes:
        self.requests.append(dict(headers))
        if self.after is not None and len(self.requests) > self.after[0]:
            self.mode = self.after[1]
        if self.mode == "bad":
            return b'{"stopped": "false", "generation": 1}'
        return json.dumps({"stopped": self.mode == "stopped", "generation": self.generation}).encode()


def write_host(home: Path, url: str, mode: str = "required") -> None:
    config = home / ".config/herdr-engineering"
    config.mkdir(parents=True, exist_ok=True)
    (config / "host.json").write_text(
        json.dumps({"control_plane_url": url, "host_id": "test-host", "token": "unused"}))
    key = config / "stop-read.key"
    key.write_text(KEY + "\n")
    key.chmod(0o600)
    (config / "stop-gate.json").write_text(
        json.dumps({"stop_gate": mode, "key_file": "~/.config/herdr-engineering/stop-read.key"}))


def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


@contextmanager
def stop_plane(home: Path, mode: str = "allow", setting: str = "required"):
    plane = Plane()
    plane.mode = mode

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = plane.reply(self.headers)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = closed_port_url() if mode == "down" else f"http://127.0.0.1:{server.server_port}"
    write_host(home, url, setting)
    try:
        yield plane
    finally:
        server.shutdown()
        server.server_close()
