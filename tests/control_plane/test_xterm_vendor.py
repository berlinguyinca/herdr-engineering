"""The vendored xterm.js: pinned, hash-checked, and served by the dashboard."""
import hashlib
import threading
import urllib.request
from pathlib import Path

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.repo import ControlPlaneRepo

ROOT = Path(__file__).resolve().parents[2]
VENDOR = ROOT / "packages" / "vendor" / "xterm"


def test_files_match_sha256sums_and_the_pins_are_documented():
    sums = dict(reversed(line.split()) for line in (VENDOR / "SHA256SUMS").read_text().splitlines())
    assert {p.name for p in VENDOR.iterdir()} == {*sums, "SHA256SUMS"} == {"LICENSE", "SHA256SUMS", "addon-fit.mjs", "xterm.css", "xterm.mjs"}
    for name, digest in sums.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
    script, notices = (ROOT / "scripts" / "vendor-xterm.sh").read_text(), (ROOT / "THIRD_PARTY_NOTICES.md").read_text()
    assert "XTERM=6.0.0" in script and "FIT=0.11.0" in script and "--ignore-scripts" in script
    assert "@xterm/xterm 6.0.0" in notices and "@xterm/addon-fit 0.11.0" in notices


def test_the_dashboard_serves_the_modules_as_javascript():
    server = ControlPlaneServer(ControlPlaneRepo(), host="127.0.0.1", port=0, allow_open=True)
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()
    try:
        for name, kind in {"xterm.mjs": "text/javascript", "addon-fit.mjs": "text/javascript", "xterm.css": "text/css"}.items():
            with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/vendor/xterm/{name}", timeout=5) as response:
                assert response.headers["Content-Type"] == kind and response.read() == (VENDOR / name).read_bytes()
    finally:
        server.shutdown()
        thread.join(timeout=5)
