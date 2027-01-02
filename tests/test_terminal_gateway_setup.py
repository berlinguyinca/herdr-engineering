"""``terminal-gateway setup|allow|disallow`` and the Tailscale app as identity source: real files in a temporary HOME, the
real ``check`` subprocess, a stand-in LocalAPI on a real Unix socket, and stand-in ``herdr``, ``launchctl`` and Tailscale
app programs. No service manager is touched."""
from __future__ import annotations

import io
import json
import os
import re
import socketserver
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest
import yaml

pytest.importorskip("aiohttp")
segno = pytest.importorskip("segno")

from herdr_engineering import terminal_gateway_identity as identity  # noqa: E402
from herdr_engineering import terminal_gateway_install as gwi  # noqa: E402
from herdr_engineering import terminal_gateway_setup as gws  # noqa: E402
from herdr_engineering.cli import main  # noqa: E402
from herdr_engineering.terminal_gateway import parse_config  # noqa: E402
from tests.test_terminal_gateway_install import (  # noqa: E402
    CONFIG,
    IP,
    LAUNCHCTL,
    NAME,
    PLIST,
    UNIT,
    snapshot,
)

REPO = Path(__file__).resolve().parents[1]
ME = "alice@example.com"
IPAD, PHONE = "alice-ipad.tail1.ts.net", "alice-phone.tail1.ts.net"
COMMAND = [sys.executable, "-m", "herdr_engineering.cli"]


def peer(label: str, os_: str, user: int = 1, **kw) -> dict:
    return {"DNSName": f"{label}.tail1.ts.net.", "HostName": label, "OS": os_, "UserID": user, "Online": True, **kw}


def tailnet_status(**change) -> dict:
    peers = [peer("alice-ipad", "iOS"), peer("alice-phone", "iOS"), peer("alice-laptop", "macOS"),
             peer("guest-phone", "iOS", user=2), peer("server", "linux", Tags=["tag:server"]),
             peer("twin", "android"), {**peer("twin", "linux"), "DNSName": "twin.other.ts.net."}]
    return {"BackendState": "Running",
            "Self": {"TailscaleIPs": [IP, "fd7a:115c:a1e0::7"], "DNSName": NAME + ".", "UserID": 1},
            "User": {"1": {"LoginName": "Alice@Example.com"}, "2": {"LoginName": "guest@other.org"}},
            "Peer": {str(i): p for i, p in enumerate(peers)}, **change}


@pytest.fixture
def home(request, monkeypatch):
    # The absolute LocalAPI socket name must fit macOS sockaddr_un, even for long test names.
    # pytest-xdist adds worker names to its temporary paths, exceeding the socket limit.
    scratch = REPO / ".herdr-test"
    scratch.mkdir(exist_ok=True)
    private = tempfile.TemporaryDirectory(prefix="", dir=scratch)
    request.addfinalizer(private.cleanup)
    tmp_path = Path(private.name)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("XDG_CONFIG_HOME", "HERDR_ENGINEERING_CONFIG", "HERDR_ENGINEERING_STATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(REPO), *sys.path]))
    monkeypatch.chdir(tmp_path)
    program(tmp_path / "bin/herdr", 'echo \'{"running": true}\'')
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    return tmp_path


def program(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


class Tailnet:
    def __init__(self) -> None:
        self.status = tailnet_status()


@pytest.fixture
def tailnet(home):
    state = Tailnet()

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            path = self.rfile.readline().decode().split()[1]
            while self.rfile.readline() not in (b"\r\n", b""):
                pass
            if path.startswith("/localapi/v0/status"):
                data = state.status
            else:
                me = state.status["Self"]
                login = "tagged-devices" if me.get("Tags") else "Alice@Example.com"
                data = {"Node": {"Name": NAME + ".", "Tags": me.get("Tags")}, "UserProfile": {"LoginName": login}}
            body = json.dumps(data).encode()
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    srv = socketserver.ThreadingUnixStreamServer("ts.sock", H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield state
    srv.shutdown()
    srv.server_close()


class Screen(io.StringIO):
    def isatty(self) -> bool:
        return True


def setup(home: Path, typed: str | None = None, **kw) -> tuple[int, str]:
    """``typed`` is what a person types at a real terminal; None means there is no terminal."""
    out = Screen()
    options = {"platform": "linux", "tailscaled_socket": "ts.sock", "activate": False, "command": COMMAND, "out": out, **kw}
    if typed is None:
        return gws.setup(home, stdin=io.StringIO(""), **options), out.getvalue()
    leader, follower = os.openpty()
    try:
        os.write(leader, typed.encode())
        with os.fdopen(os.dup(follower)) as tty:
            return gws.setup(home, stdin=tty, **options), out.getvalue()
    finally:
        os.close(leader)
        os.close(follower)


def typing(home: Path, path: str = CONFIG) -> list[str]:
    return yaml.safe_load((home / path).read_text())["terminal_gateway"]["control_nodes"]


def change(home: Path, device: str, *, add: bool = True, **kw) -> str:
    out = io.StringIO()
    gwi.set_typing(home, [device], add=add, **{"platform": "linux", "yes": True, "activate": False,
                                                "command": COMMAND, "out": out, **kw})
    return out.getvalue()


def installed(home: Path, *devices: str, **kw) -> None:
    gwi.install(home, **{"platform": "linux", "tailscaled_socket": str(home / "ts.sock"), "yes": True, "activate": False,
                         "command": COMMAND, "out": io.StringIO(), "allow_typing": list(devices), **kw})


# setup

def test_setup_installs_watch_only_and_shows_link_and_code(home, tailnet):
    code, out = setup(home, "y\n\n")
    assert code == 0 and typing(home) == []
    assert str(home / CONFIG) in out and str(home / UNIT) in out  # said before it asks
    assert f"herdr://add?address={NAME}\n" in out and "▀" in out
    assert "FULL SHELL ACCESS" in out
    assert "1) alice-ipad.tail1.ts.net" in out and "2) alice-phone.tail1.ts.net" in out
    for other in ("alice-laptop", "guest-phone", "server.tail1", "twin.other"):
        assert other not in out


def test_setup_allows_only_what_was_picked_and_confirmed(home, tailnet):
    code, out = setup(home, "y\n2\ny\n")
    assert code == 0 and typing(home) == [PHONE]
    assert setup(home, "y\n\n")[0] == 0 and typing(home) == [PHONE]  # again: nothing lost, nothing more


@pytest.mark.parametrize("answer", ["y\n1\n\n", "y\n1\nno\n", "y\n9\n", "y\nall\n", "y\n0\n", "y\n1 x\n", "y\n\n"])
def test_setup_gives_typing_to_nobody_unless_clearly_told(home, tailnet, answer):
    assert setup(home, answer)[0] == 0 and typing(home) == []


def test_setup_without_a_terminal_changes_nothing(home, tailnet):
    before = snapshot(home)
    code, out = setup(home)
    assert code == 1 and "--yes" in out and snapshot(home) == before


def test_setup_with_yes_installs_but_never_asks_about_typing(home, tailnet):
    code, out = setup(home, yes=True)
    assert code == 0 and typing(home) == [] and "Which may type" not in out and "terminal-gateway allow" in out


def test_setup_declined_changes_nothing(home, tailnet):
    before = snapshot(home)
    assert setup(home, "n\n")[0] == 1 and snapshot(home) == before


def test_setup_again_without_a_terminal_leaves_a_stopped_gateway_alone(home, tailnet):
    installed(home, IPAD)
    before = snapshot(home)
    assert setup(home)[0] == 1 and snapshot(home) == before
    assert setup(home, yes=True)[0] == 0 and typing(home) == [IPAD]


def test_setup_keeps_hand_edits(home, tailnet):
    installed(home)
    (home / CONFIG).write_text((home / CONFIG).read_text() + "# mine\n")
    before = snapshot(home)
    code, out = setup(home, yes=True)
    assert code == 1 and "--force" in out and snapshot(home) == before


@pytest.mark.parametrize(("break_it", "says"), [
    (lambda home, net: (home / "bin/herdr").unlink(), "herdr.dev"),
    (lambda home, net: program(home / "bin/herdr", "echo '{\"running\": false}'"), "start it: herdr"),
    (lambda home, net: net.status.update(BackendState="Stopped"), "tailscale up"),
    (lambda home, net: net.status["Self"].update(Tags=["tag:server"]), "--config"),
    (lambda home, net: (home / "ts.sock").unlink(), "tailscaled"),
])
def test_setup_says_what_is_missing_and_changes_nothing(home, tailnet, break_it, says):
    break_it(home, tailnet)
    before = snapshot(home)
    code, out = setup(home, "y\n\n")
    assert code == 1 and says in out and "Nothing was changed" in out and snapshot(home) == before


def test_setup_names_the_command_for_a_missing_extra(home, tailnet, monkeypatch):
    monkeypatch.setattr(gws, "EXTRA_MODULES", ("aiohttp", "no_such_module_here"))
    code, out = setup(home, "y\n\n")
    assert code == 1 and f"{sys.executable} -m pip install -e '{REPO}[terminal-gateway]'" in out
    assert not (home / CONFIG).exists()


def test_setup_refuses_a_busy_port(home, tailnet, monkeypatch):
    monkeypatch.setattr(gwi, "listening", lambda host, port: True)
    code, out = setup(home, "y\n\n", activate=True)
    assert code == 1 and "--port" in out and not (home / CONFIG).exists()


def test_the_code_is_the_link_on_any_background():
    link = f"herdr://add?address={NAME}%3A30000"
    lines = gws.qr_text(link).splitlines()
    top, bottom = [], []
    for line in lines:
        cells = re.findall(r"\x1b\[38;5;(16|231);48;5;(16|231)m▀", line)
        assert line.endswith("\x1b[0m") and cells  # both colours are set, so the terminal's own do not matter
        top.append([int(fg == "16") for fg, _ in cells])
        bottom.append([int(bg == "16") for _, bg in cells])
    drawn = [row for pair in zip(top, bottom, strict=True) for row in pair]
    wanted = [list(row) for row in segno.make(link, error="m", micro=False).matrix_iter(border=4)]
    assert drawn[: len(wanted)] == wanted and not any(map(any, drawn[len(wanted):]))


def test_status_shows_the_code_when_asked(home, tailnet):
    installed(home)
    plain, coded = io.StringIO(), io.StringIO()
    gwi.status(home, platform="linux", out=plain)
    gwi.status(home, platform="linux", qr=True, out=coded)
    assert "▀" not in plain.getvalue() and "▀" in coded.getvalue()


# allow and disallow

def test_allow_and_disallow_keep_the_others(home, tailnet):
    installed(home, IPAD)
    before = yaml.safe_load((home / CONFIG).read_text())["terminal_gateway"]
    out = change(home, "Alice-Phone")
    assert typing(home) == [IPAD, PHONE] and "FULL SHELL ACCESS" in out
    after = yaml.safe_load((home / CONFIG).read_text())["terminal_gateway"]
    assert {**after, "control_nodes": [IPAD]} == before
    assert gwi._state(home / CONFIG) == "ours" and stat.S_IMODE((home / CONFIG).stat().st_mode) == 0o600
    change(home, "alice-ipad", add=False)
    assert typing(home) == [PHONE]
    change(home, PHONE + ".", add=False)
    assert typing(home) == []


@pytest.mark.parametrize(("device", "says"), [
    ("twin", "more than one"), ("nobody", "knows no device"), ("alice-ipad.evil.ts.net", "knows no device"),
    ("alice", "knows no device"), ("guest-phone", "may not watch"), ("server", "tagged")])
def test_allow_refuses_what_is_not_clearly_one_of_your_devices(home, tailnet, device, says):
    installed(home, IPAD)
    before = snapshot(home)
    with pytest.raises(gwi.InstallError, match=says):
        change(home, device)
    assert snapshot(home) == before


def test_allow_needs_tailscale_but_disallow_does_not(home, tailnet):
    installed(home, IPAD)
    (home / "ts.sock").unlink()
    with pytest.raises(gwi.InstallError, match="nothing was changed"):
        change(home, PHONE)
    assert typing(home) == [IPAD]
    change(home, "alice-ipad", add=False)  # taking away must work when other things do not
    assert typing(home) == []


def test_disallow_refuses_a_name_that_is_not_listed(home, tailnet):
    installed(home, IPAD)
    before = snapshot(home)
    with pytest.raises(gwi.InstallError, match=IPAD):
        change(home, "alice-phone", add=False)
    assert snapshot(home) == before


@pytest.mark.parametrize("add", [True, False])
def test_changing_typing_asks_first(home, tailnet, add):
    installed(home, IPAD)
    before = snapshot(home)
    device = PHONE if add else IPAD
    with pytest.raises(gwi.InstallError, match="--yes"):
        change(home, device, add=add, yes=False, stdin=io.StringIO("y\n"))
    assert snapshot(home) == before


def test_changing_typing_keeps_the_guard_on_edited_files(home, tailnet):
    with pytest.raises(gwi.InstallError, match="setup"):
        change(home, PHONE)
    installed(home, IPAD)
    original = (home / CONFIG).read_text()
    (home / CONFIG).write_text(original + "# mine\n")
    before = snapshot(home)
    for add, device in ((True, PHONE), (False, IPAD)):
        with pytest.raises(gwi.InstallError, match="--force"):
            change(home, device, add=add)
    assert snapshot(home) == before
    change(home, IPAD, add=False, force=True)
    assert typing(home) == []
    (home / CONFIG).write_text("terminal_gateway: {control_nodes: []}\n")  # not install's at all
    with pytest.raises(gwi.InstallError, match="not written by install"):
        change(home, PHONE, force=True)


def test_allow_that_fails_the_check_keeps_the_old_list(home, tailnet):
    installed(home, IPAD)
    before = snapshot(home)
    with pytest.raises(gwi.InstallError, match="check says no"):
        change(home, PHONE, command=[sys.executable, "-c", "raise SystemExit('check says no')"])
    assert snapshot(home) == before


def test_allow_on_a_named_gateway_touches_only_it(home, tailnet):
    installed(home, IPAD)
    mine = home / "mine.yaml"
    mine.write_text(yaml.safe_dump({"terminal_gateway": {
        "bind": IP, "port": 29991, "users": [ME], "tailscaled_socket": str(home / "ts.sock")}}))
    installed(home, config=mine, name="two", tailscaled_socket=None)
    first = (home / CONFIG).read_text()
    change(home, PHONE, name="two")
    assert typing(home, CONFIG.replace(".yaml", "-two.yaml")) == [PHONE] and (home / CONFIG).read_text() == first


def test_allow_restarts_a_running_service_only(home, tailnet, monkeypatch):
    program(home / "bin/launchctl", LAUNCHCTL.removeprefix("#!/bin/sh\n"))
    monkeypatch.setattr(gwi, "listening", lambda host, port: (home / "loaded").exists())
    installed(home, platform="darwin", activate=True)
    count = lambda: (home / "launchctl.log").read_text().count("bootstrap ")  # noqa: E731
    change(home, PHONE, platform="darwin", activate=True)
    assert count() == 2 and typing(home) == [PHONE] and (home / PLIST).exists()
    (home / "loaded").unlink()  # stopped by its owner: changing the list must not start it
    out = change(home, PHONE, add=False, platform="darwin", activate=True)
    assert count() == 2 and "not running" in out and typing(home) == []


def test_command_line_without_a_terminal_changes_nothing(home, tailnet, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    before = snapshot(home)
    assert main(["terminal-gateway", "setup", "--tailscaled-socket", "ts.sock"]) == 1
    assert main(["terminal-gateway", "allow", IPAD]) == 1
    assert main(["terminal-gateway", "disallow", IPAD, "--name", "x"]) == 1
    assert snapshot(home) == before


# the Tailscale app of macOS

WHOIS = {"Node": {"Name": IPAD + ".", "Tags": None}, "UserProfile": {"LoginName": "Alice@Example.com"}}
APP = """d=${0%/*}
echo "$TAILSCALE_BE_CLI $@" >> "$d/asked"
if [ -e "$d/error" ]; then /bin/cat "$d/error" >&2; exit 1; fi
if [ -e "$d/slow" ]; then exec /bin/sleep 5; fi
/bin/cat "$d/$1.json"
"""


@pytest.fixture
def app(home, monkeypatch):
    cli = program(home / "Tailscale.app/Contents/MacOS/Tailscale", APP)
    for folder in (cli.parent, cli.parent.parent, cli.parent.parent.parent):
        folder.chmod(0o755)
    (cli.parent / "whois.json").write_text(json.dumps(WHOIS))
    (cli.parent / "status.json").write_text(json.dumps(tailnet_status()))
    monkeypatch.setattr(identity, "APP_CLI", str(cli))
    monkeypatch.setattr(identity, "PLATFORM", "darwin")
    monkeypatch.setattr(identity, "TAILSCALED_SOCKETS", (str(home / "none.sock"),))
    return cli


def config_for(home: Path, **kw):
    return parse_config({"bind": IP, "users": [ME], "control_nodes": [IPAD], **kw}, state_dir=home)


def test_without_a_socket_the_app_names_the_caller(home, app):
    ident = config_for(home).lookup("100.64.0.9")
    assert (ident.user, ident.node, ident.tags) == (ME, IPAD, ())
    assert (app.parent / "asked").read_text() == "1 whois --json 100.64.0.9\n"


def test_the_app_is_only_for_a_mac_without_a_socket(home, app, monkeypatch):
    for make in (lambda: (home / "none.sock").touch(), lambda: monkeypatch.setattr(identity, "PLATFORM", "linux")):
        make()
        with pytest.raises(OSError):
            config_for(home).lookup("100.64.0.9")
        (home / "none.sock").unlink(missing_ok=True)
    with pytest.raises(OSError):
        config_for(home, tailscaled_socket=str(home / "other.sock")).lookup("100.64.0.9")
    assert not (app.parent / "asked").exists()


def test_an_unknown_address_is_nobody(home, app):
    (app.parent / "error").write_text("peer not found\n")
    assert config_for(home).lookup("100.64.0.9") is None


@pytest.mark.parametrize("answer", [
    "not json", "[]", "{}", json.dumps({"Node": WHOIS["Node"]}), json.dumps({**WHOIS, "Node": {}}),
    json.dumps({**WHOIS, "UserProfile": {"Login": ME}}), json.dumps({**WHOIS, "Node": {"Name": IPAD, "Tags": "tag:x"}})])
def test_an_app_that_answers_differently_identifies_nobody(home, app, answer):
    (app.parent / "whois.json").write_text(answer)
    with pytest.raises((OSError, ValueError)):
        config_for(home).lookup("100.64.0.9")


@pytest.mark.parametrize("trouble", ["error", "slow"])
def test_an_app_that_fails_identifies_nobody(home, app, monkeypatch, trouble):
    monkeypatch.setattr(identity, "APP_SECONDS", 0.5)
    (app.parent / trouble).write_text("is Tailscale running?\n")
    with pytest.raises(OSError):
        config_for(home).lookup("100.64.0.9")


def test_only_an_address_is_ever_passed_to_the_app(home, app):
    with pytest.raises(ValueError):
        config_for(home).lookup("--help")
    assert not (app.parent / "asked").exists()


@pytest.mark.parametrize("spoil", [
    lambda cli: cli.chmod(0o757), lambda cli: cli.parent.chmod(0o777), lambda cli: cli.chmod(0o644),
    lambda cli: (cli.rename(cli.with_name("real")), cli.symlink_to("real"))])
def test_an_app_somebody_else_could_change_is_not_run(home, app, spoil):
    spoil(app)
    with pytest.raises(OSError):
        config_for(home).lookup("100.64.0.9")
    assert not (app.parent / "asked").exists()


def test_setup_works_with_the_app_alone(home, app):
    program(home / "check", "exit 0")  # the real check is another process, which cannot be pointed at the stand-in
    code, out = setup(home, "y\n1\ny\n", platform="darwin", tailscaled_socket=None, command=[str(home / "check")])
    assert code == 0 and typing(home) == [IPAD] and "Tailscale app" in out


def test_setup_explains_an_app_that_does_not_answer(home, app):
    (app.parent / "error").write_text("failed to connect\n")
    code, out = setup(home, "y\n", platform="darwin", tailscaled_socket=None)
    assert code == 1 and "Tailscale app" in out and not (home / CONFIG).exists()
