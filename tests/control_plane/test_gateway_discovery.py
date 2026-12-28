"""Only trusted fleet peers can supply enrollment addresses, and only their own."""

import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from herdr_engineering.control_plane.app_enrollment import enrollment
from scripts.app_enrollment_discovery import inventory_hosts, publish, read_reports


def test_only_online_fleet_dns_names_and_never_arbitrary_targets():
    status = {
        "Self": {"DNSName": "desk.example.ts.net."},
        "Peer": {
            "one": {"DNSName": "Laptop.example.ts.net.", "Online": True},
            "two": {"DNSName": "offline.example.ts.net.", "Online": False},
            "three": {"DNSName": "other.example.ts.net.", "Online": True},
            "four": {"DNSName": "shared.elsewhere.ts.net.", "Online": True},
        },
    }
    hosts = inventory_hosts(status, {"desk", "laptop", "offline", "shared", "-option"})
    assert hosts == {"desk": "desk.example.ts.net", "laptop": "laptop.example.ts.net"}


def test_named_gateway_and_invalid_reports():
    report = """default desk.example.ts.net
remote desk.example.ts.net:29991
invalid elsewhere.example.ts.net
invalid desk.example.ts.net:70000
invalid desk.example.ts.net?bad
--bad desk.example.ts.net:29993
"""
    assert read_reports("desk.example.ts.net", report) == {
        "desk": "http://desk.example.ts.net:29990",
        "desk / remote": "http://desk.example.ts.net:29991",
    }


def test_discovery_is_optional_fresh_and_manual_addresses_win(tmp_path):
    manual = {"desk": "https://pinned.example:443"}
    assert len(enrollment(manual, tmp_path)) == 1
    discovered = {
        "desk": "http://desk.example.ts.net:29990",
        "other": "http://other.example.ts.net:29990",
    }
    publish(tmp_path, discovered)
    assert (tmp_path / "gateways.json").stat().st_mode & 0o777 == 0o600
    result = enrollment(manual, tmp_path)
    assert parse_qs(urlsplit(result[0]["link"]).query)["address"] == [
        manual["desk"],
        discovered["other"],
    ]
    assert len(enrollment(None, tmp_path)) == 3
    assert enrollment(None, tmp_path, now=time.time() + 301) == []
    assert enrollment(None, tmp_path, now=time.time() - 3600) == []
    publish(tmp_path, {})
    assert enrollment(None, tmp_path) == []


@pytest.mark.parametrize(
    "bad",
    [None, {"host": "https://external.example"}, [], {"host": "http://host.example.ts.net:0"}],
)
def test_invalid_inventory_cannot_change_pins(tmp_path, bad):
    path = tmp_path / "gateways.json"
    path.write_text(json.dumps({"updated": time.time(), "gateways": bad}))
    path.chmod(0o600)
    result = enrollment({"known": "https://known.example"}, tmp_path)
    assert len(result) == 1 and result[0]["label"] == "known"


def test_enrollment_mount_is_private_to_web():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "deploy/control-plane/compose.yaml").read_text())["services"]
    mounts = [
        (name, volume)
        for name, service in services.items()
        for volume in service.get("volumes", [])
        if "/run/herdr-enrollment" in str(volume)
    ]
    assert mounts == [
        (
            "control-plane-web",
            "${HOME}/.local/state/herdr-engineering/app-enrollment:/run/herdr-enrollment:ro",
        )
    ]


def test_proxy_rollout_refuses_new_or_public_listeners():
    import runpy
    from pathlib import Path

    validate = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "deploy/control-plane/deploy-state.py")
    )["existing_proxy_port"]
    assert validate("100.64.0.5", "100.64.0.5", "8089") == 8089
    for values in [
        ("0.0.0.0", "0.0.0.0", "8080"),
        ("100.64.0.5", "100.64.0.6", "8089"),
        ("127.0.0.1", "127.0.0.1", "0"),
        ("203.0.113.1", "203.0.113.1", "8089"),
    ]:
        with pytest.raises(ValueError):
            validate(*values)


def test_uninstalled_machine_cannot_publish(tmp_path):
    import subprocess

    from scripts.app_enrollment_discovery import REPORT

    result = subprocess.run(
        ["sh", "-s"],
        input=REPORT,
        text=True,
        env={"HOME": str(tmp_path)},
        capture_output=True,
        check=True,
    )
    assert not result.stdout


def test_failed_publish_leaves_no_partial_report(tmp_path):
    destination = tmp_path / "gateways.json"
    destination.mkdir()
    with pytest.raises(OSError):
        publish(tmp_path, {})
    assert list(tmp_path.iterdir()) == [destination]


def test_controller_alone_can_report_a_gateway():
    status = {"Self": {"DNSName": "desk.example.ts.net."}, "Peer": None}
    assert inventory_hosts(status, {"desk"}) == {"desk": "desk.example.ts.net"}
