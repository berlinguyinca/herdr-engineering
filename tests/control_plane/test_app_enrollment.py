import json
import threading
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.fleet_config import FleetConfigStore


def test_operator_setup_link(tmp_path):
    path = tmp_path / "fleet.yaml"
    path.write_text(
        "version: 1\nhosts: {}\nsections:\n  control_plane:\n    roles: [control-plane]\n    values:\n      terminal_gateways:\n        laptop: http://laptop.example.ts.net:29990\n"
    )
    path.chmod(0o600)
    server = ControlPlaneServer(
        ControlPlaneRepo(),
        fleet_config=FleetConfigStore(path),
        api_keys={"op": "operator", "read": "viewer"},
    )
    threading.Thread(target=server.serve, daemon=True).start()
    server.wait_until_ready()
    try:

        def post(key):
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/v1/app-enrollment",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-API-Key": key},
            )
            return urllib.request.urlopen(req, timeout=5)

        with pytest.raises(urllib.error.HTTPError) as denied:
            post("read")
        assert denied.value.code == 403
        with post("op") as response:
            assert response.headers["Cache-Control"] == "no-store"
            (item,) = json.load(response)["codes"]
            assert item["link"] == "herdr://add?address=http%3A%2F%2Flaptop.example.ts.net%3A29990"
            assert item["qr"].startswith("data:image/png;base64,")
        path.write_text("invalid: [")
        with pytest.raises(urllib.error.HTTPError) as unreadable:
            post("op")
        assert unreadable.value.code == 503
    finally:
        server.shutdown()


def test_codes_batch_only_configured_addresses():
    from herdr_engineering.control_plane.app_enrollment import codes

    addresses = ["https://one.example:443", "http://two.example.ts.net:29990"]
    result = codes(dict(zip(["one", "two"], addresses)))
    assert len(result) == 3
    assert parse_qs(urlsplit(result[0]["link"]).query) == {"address": addresses}
    assert codes(None) == []
    for bad in (
        "https://user:secret@example.org",
        "https://example.org/?secret",
        "javascript:x",
        "http://example.org",
        "http://one.ts.net:0",
        "http://one.ts.net:70000",
    ):
        with pytest.raises(ValueError):
            codes({"host": bad})
