"""``terminal-gateway install|uninstall|status``: real files in a temporary HOME, the real ``check`` subprocess, and a
stand-in LocalAPI on a real Unix socket (as in test_fabric_access). systemd is never touched: ``activate=False``."""
from __future__ import annotations

import io
import json
import os
import socket
import socketserver
import stat
import sys
import threading
from pathlib import Path

import pytest
import yaml

pytest.importorskip("aiohttp")

from herdr_engineering import terminal_gateway_install as gwi  # noqa: E402
from herdr_engineering.cli import main  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
IP, NAME = "100.64.0.7", "bender.tail1.ts.net"
IPAD = "alice-ipad.tail1.ts.net"
CONFIG = ".config/herdr-engineering/terminal-gateway.yaml"
UNIT = ".config/systemd/user/herdr-eng-terminal-gateway.service"


def localapi(sock: str, *, tags: list[str] | None = None, login: str = "Alice@Example.com"):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            path = self.rfile.readline().decode().split()[1]
            while self.rfile.readline() not in (b"\r\n", b""):
                pass
            if path.startswith("/localapi/v0/status"):
                data = {"Self": {"TailscaleIPs": ["fd7a:115c:a1e0::7", IP]}}
            else:
                data = {"Node": {"Name": NAME + ".", "Tags": tags},
                        "UserProfile": {"LoginName": "tagged-devices" if tags else login}}
            body = json.dumps(data).encode()
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    srv = socketserver.ThreadingUnixStreamServer(sock, H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("XDG_CONFIG_HOME", "HERDR_ENGINEERING_CONFIG", "HERDR_ENGINEERING_STATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHONPATH", str(REPO))  # for the ``check`` subprocess
    monkeypatch.chdir(tmp_path)  # a relative socket path stays short of the Unix limit
    herdr = tmp_path / "bin/herdr"
    herdr.parent.mkdir()
    herdr.write_text("#!/bin/sh\nexit 1\n")  # only its path is looked up; install never runs it
    herdr.chmod(0o755)
    monkeypatch.setenv("PATH", str(herdr.parent))  # no systemctl or loginctl either
    return tmp_path


@pytest.fixture
def tailnet(home):
    srv = localapi("ts.sock")
    yield "ts.sock"
    srv.shutdown()
    srv.server_close()


def install(home: Path, sock: str, **kw) -> str:
    out = io.StringIO()
    gwi.install(home, **{"platform": "linux", "tailscaled_socket": sock, "yes": True, "activate": False,
                         "command": [sys.executable, "-m", "herdr_engineering.cli"], "out": out, **kw})
    return out.getvalue()


def section(home: Path) -> dict:
    return yaml.safe_load((home / CONFIG).read_text())["terminal_gateway"]


def snapshot(home: Path) -> dict[str, str]:
    return {str(p.relative_to(home)): p.read_text() for p in home.rglob("*") if p.is_file()}


def test_install_is_watch_only_private_and_prints_the_link(home, tailnet):
    out = install(home, tailnet)
    cfg = section(home)
    assert cfg["bind"] == IP and cfg["users"] == ["alice@example.com"] and cfg["hosts"] == [NAME]
    assert cfg["control_nodes"] == [] and cfg["port"] == 29990
    assert cfg["herdr_bin"] == str(home / "bin/herdr")
    assert stat.S_IMODE((home / CONFIG).stat().st_mode) == 0o600
    unit = (home / UNIT).read_text()
    assert f'Environment="HERDR_ENGINEERING_CONFIG={home / CONFIG}"' in unit
    assert '"terminal-gateway" "serve"' in unit and "WantedBy=default.target" in unit
    assert f"herdr://add?address={NAME}\n" in out and "watch-only" in out
    assert not (home / ".config/herdr-engineering/config.yaml").exists()


def test_allow_typing_names_the_devices_and_warns(home, tailnet):
    out = install(home, tailnet, allow_typing=[IPAD], port=30000)
    assert section(home)["control_nodes"] == [IPAD] and section(home)["port"] == 30000
    assert "FULL SHELL ACCESS" in out and IPAD in out
    assert f"herdr://add?address={NAME}%3A30000\n" in out


def test_a_short_device_name_is_refused(home, tailnet):
    with pytest.raises(gwi.InstallError, match="full tailnet names"):
        install(home, tailnet, allow_typing=["alice-ipad"])
    assert not (home / CONFIG).exists()


def test_dry_run_prints_both_files_and_changes_nothing(home, tailnet):
    before = snapshot(home)
    out = install(home, tailnet, dry_run=True, yes=False)
    assert "bind: 100.64.0.7" in out and "ExecStart=" in out
    assert snapshot(home) == before and not (home / ".config").exists()


@pytest.mark.parametrize("answer", ["", "y\n"])
def test_without_a_tty_and_without_yes_it_refuses(home, tailnet, answer):
    with pytest.raises(gwi.InstallError, match="--yes"):
        install(home, tailnet, yes=False, stdin=io.StringIO(answer))
    assert not (home / CONFIG).exists()


@pytest.mark.parametrize(("answer", "installed"), [(b"y\n", True), (b"\n", False), (b"no\n", False)])
def test_on_a_terminal_it_asks(home, tailnet, answer, installed):
    leader, follower = os.openpty()
    try:
        os.write(leader, answer)
        with os.fdopen(os.dup(follower)) as tty:
            if installed:
                install(home, tailnet, yes=False, stdin=tty)
            else:
                with pytest.raises(gwi.InstallError, match="nothing was changed"):
                    install(home, tailnet, yes=False, stdin=tty)
    finally:
        os.close(leader)
        os.close(follower)
    assert (home / CONFIG).exists() is installed


def test_rerun_is_idempotent_and_hand_edits_need_force(home, tailnet):
    install(home, tailnet, allow_typing=[IPAD])
    first = snapshot(home)
    install(home, tailnet, allow_typing=[IPAD])
    assert snapshot(home) == first
    install(home, tailnet)  # an unedited file of ours follows the new options: typing is revoked
    assert section(home)["control_nodes"] == []
    for name in (CONFIG, UNIT):
        kept = (home / name).read_text()
        (home / name).write_text(kept + "# mine\n")
        before = snapshot(home)
        with pytest.raises(gwi.InstallError, match="--force"):
            install(home, tailnet)
        assert snapshot(home) == before
        install(home, tailnet, force=True)
        assert (home / name).read_text() == kept


@pytest.mark.parametrize("where", ["home", "env"])
def test_a_terminal_gateway_section_in_the_live_config_is_not_merged(home, tailnet, monkeypatch, where):
    live = home / (".config/herdr-engineering/config.yaml" if where == "home" else "fleet.yaml")
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text("terminal_gateway: {users: [bob@example.com]}\n")
    if where == "env":
        monkeypatch.setenv("HERDR_ENGINEERING_CONFIG", str(live))
    with pytest.raises(gwi.InstallError, match="already has a terminal_gateway section"):
        install(home, tailnet)
    assert not (home / CONFIG).exists()


@pytest.mark.parametrize("kw", [{"tags": ["tag:server"]}, {"login": ""}])
def test_tagged_hosts_are_refused(home, kw):
    srv = localapi("tagged.sock", **kw)
    try:
        with pytest.raises(gwi.InstallError, match="tagged"):
            install(home, "tagged.sock")
    finally:
        srv.shutdown()
        srv.server_close()
    assert not (home / CONFIG).exists()


def test_an_unreachable_tailscaled_is_explained(home):
    with pytest.raises(gwi.InstallError, match="tailscaled"):
        install(home, "missing.sock")


def test_a_failing_check_enables_nothing_and_keeps_the_old_config(home, tailnet):
    command = [sys.executable, "-c", "raise SystemExit('check says no')"]
    with pytest.raises(gwi.InstallError, match="check says no"):
        install(home, tailnet, command=command)
    assert not (home / CONFIG).exists() and not (home / UNIT).exists()
    install(home, tailnet)
    before = snapshot(home)
    with pytest.raises(gwi.InstallError):
        install(home, tailnet, command=command, allow_typing=[IPAD])
    assert snapshot(home) == before


def test_without_systemd_nothing_is_written(home, tailnet):
    with pytest.raises(gwi.InstallError, match="systemd user services"):
        install(home, tailnet, activate=True)
    assert not (home / CONFIG).exists()


@pytest.mark.parametrize("action", [gwi.install, gwi.uninstall, gwi.status])
def test_macos_is_refused(home, action):
    with pytest.raises(gwi.InstallError, match="macOS"):
        action(home, platform="darwin")
    assert not (home / ".config").exists()


def test_uninstall_removes_only_what_install_wrote(home, tailnet):
    live = home / ".config/herdr-engineering/config.yaml"
    live.parent.mkdir(parents=True)
    live.write_text("version: 1\n")
    install(home, tailnet)
    (home / CONFIG).write_text((home / CONFIG).read_text() + "# mine\n")
    out = io.StringIO()
    gwi.uninstall(home, platform="linux", activate=False, out=out)
    assert not (home / UNIT).exists() and (home / CONFIG).exists() and "--force" in out.getvalue()
    gwi.uninstall(home, platform="linux", activate=False, force=True, out=out)
    assert not (home / CONFIG).exists() and live.read_text() == "version: 1\n"
    (home / UNIT).write_text("[Service]\nExecStart=/bin/true\n")  # not ours
    gwi.uninstall(home, platform="linux", activate=False, force=True, out=out)
    assert (home / UNIT).exists()


def test_uninstall_keeps_the_unit_when_it_cannot_stop_the_service(home, tailnet):
    install(home, tailnet)
    before = snapshot(home)
    with pytest.raises(gwi.InstallError, match="could not stop"):
        gwi.uninstall(home, platform="linux", out=io.StringIO())
    assert snapshot(home) == before


def test_status_before_and_after_install(home, tailnet):
    out = io.StringIO()
    assert gwi.status(home, platform="linux", out=out) == 1
    assert "configured: no" in out.getvalue() and "herdr://" not in out.getvalue()
    install(home, tailnet)
    out = io.StringIO()
    assert gwi.status(home, platform="linux", out=out) == 1  # nothing was started
    text = out.getvalue()
    assert "configured: yes" in text and "running: no" in text and "listening: no" in text
    assert f"address: {NAME}\n" in text and f"herdr://add?address={NAME}\n" in text


def test_the_live_config_cannot_add_typing_later(home, tailnet, monkeypatch):
    install(home, tailnet)
    live = home / ".config/herdr-engineering/config.yaml"
    live.write_text(f"terminal_gateway: {{control_nodes: [{IPAD}], origins: ['https://evil.example'], port: 30001}}\n")
    monkeypatch.setenv("HERDR_ENGINEERING_CONFIG", str(home / CONFIG))
    served = gwi.parse_config(gwi.load_config()["terminal_gateway"], state_dir=home)  # as ``serve`` reads it
    assert not served.control_nodes and not served.origins and served.port == 29990


def test_a_port_held_by_something_else_is_refused(home):
    with socket.create_server(("127.0.0.1", 0)) as srv:
        port = srv.getsockname()[1]
        with pytest.raises(gwi.InstallError, match="already listens"):
            gwi._require_free_port("127.0.0.1", port)
    gwi._require_free_port("127.0.0.1", port)


def test_a_service_that_does_not_come_up_is_reported(home):
    with pytest.raises(gwi.InstallError, match="did not come up"):
        gwi._wait_until_up("127.0.0.1", 1, seconds=0.1)


def test_listening_means_something_accepts_on_the_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert gwi.listening("127.0.0.1", port)
    assert not gwi.listening("127.0.0.1", port)


def test_command_line(home, capsys):
    with pytest.raises(SystemExit):
        main(["terminal-gateway", "install", "--help"])
    assert "full shell access" in " ".join(capsys.readouterr().out.split())
    code = main(["terminal-gateway", "install", "--dry-run", "--tailscaled-socket", "missing.sock",
                 "--allow-typing", IPAD])
    err = capsys.readouterr().err
    assert code == 1 and ("macOS" if sys.platform == "darwin" else "tailscaled") in err
