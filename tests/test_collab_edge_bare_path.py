"""The collab edge must not answer the bare /api/v1/collab path with nginx's automatic redirect, whose Location
carries the internal operator port. Run against a real nginx (docker); skipped when docker is unavailable."""
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

NGINX_CONF = Path(__file__).resolve().parents[1] / "deploy" / "control-plane" / "collab-edge" / "nginx.conf"
PORT = 18482


def _operator_block() -> str:
    text = NGINX_CONF.read_text()
    start = text.index("listen 8082;")
    return text[start:text.index("\n  }\n", start)]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _status(path: str) -> int:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        return opener.open(f"http://127.0.0.1:{PORT}{path}", timeout=5).status
    except urllib.error.HTTPError as err:
        return err.code


def _require_docker() -> None:
    if os.environ.get("HERDR_SKIP_DOCKER") == "1":
        pytest.skip("HERDR_SKIP_DOCKER=1")
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode != 0:
        pytest.skip("no docker daemon is reachable")


def test_bare_collab_path_is_404_not_a_redirect_to_the_internal_port(tmp_path):
    _require_docker()
    block = _operator_block()
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "events {}\nhttp {\n  limit_req_zone $binary_remote_addr zone=hcn_req:1m rate=10r/s;\n"
        "  upstream collab_operator { server 127.0.0.1:9; }\n  server {\n    " + block
        + "\n  }\n}\n")
    name = f"collab-edge-bare-path-{PORT}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-v", f"{conf}:/etc/nginx/nginx.conf:ro",
                    "-p", f"127.0.0.1:{PORT}:8082", "nginx:alpine"], check=True, capture_output=True)
    try:
        for _ in range(40):
            try:
                if _status("/") == 404:
                    break
            except OSError:
                pass
            time.sleep(0.25)
        else:
            pytest.fail("nginx did not come up: " + subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr)
        assert _status("/api/v1/collab") == 404
        assert _status("/api/v1/collab/rooms") == 502  # prefix location still proxies (upstream is a dead port)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
