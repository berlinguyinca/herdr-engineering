"""``herdr-eng terminal-gateway install|uninstall|status``: the gateway as a systemd user service on one Linux host.

Install writes two files and nothing else: a config of its own (never the user's ``config.yaml``) and a unit that
points ``HERDR_ENGINEERING_CONFIG`` at it. Each starts with a hash of its body, so that a hand-edited file is
recognised and neither overwritten nor removed without ``--force``.
"""
from __future__ import annotations

import hashlib
import io
import ipaddress
import os
import pwd
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

import yaml

from .build_hygiene import _has_systemd_user_bus, _systemd_quote, _unit_path, default_command
from .config import load_config
from .fabric_access import TailscaleWhois
from .terminal_gateway import (
    DEFAULT_PORT,
    TAILSCALED_SOCKETS,
    GatewayConfig,
    GatewayConfigError,
    parse_config,
)

UNIT = "herdr-eng-terminal-gateway.service"
_HEADER = "# Written by `herdr-eng terminal-gateway install`; body sha256:"
_UNIT_TEXT = """[Unit]
Description=HerdR Engineering terminal gateway

[Service]
{environment}
ExecStart={command}
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=default.target
"""


class InstallError(Exception):
    pass


def _require_linux(platform: str | None) -> None:
    platform = platform or sys.platform
    if platform == "darwin":
        raise InstallError("macOS is not supported: the gateway is untested there; see docs/operations/terminal-gateway.md")
    if not platform.startswith("linux"):
        raise InstallError(f"only Linux with systemd user services is supported, not {platform}")


def _config_path(home: Path) -> Path:
    return home / ".config/herdr-engineering/terminal-gateway.yaml"


def _stamp(body: str) -> str:
    return f"{_HEADER}{hashlib.sha256(body.encode()).hexdigest()}\n{body}"


def _state(path: Path) -> str:
    """``absent``; ``ours`` (as written); ``edited`` (written by install, then changed); ``foreign``."""
    if not path.exists():
        return "absent"
    text = path.read_text(errors="replace")
    if not text.startswith(_HEADER):
        return "foreign"
    return "ours" if text == _stamp(text.partition("\n")[2]) else "edited"


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), mode)
        fh.write(text)
    os.replace(temp, path)


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def _live_config_has_section(home: Path) -> bool:
    env = os.environ.get("HERDR_ENGINEERING_CONFIG", "")
    paths = [home / ".config/herdr-engineering/config.yaml", *(Path(p) for p in env.split(os.pathsep) if p)]
    return "terminal_gateway" in load_config([p for p in paths if p != _config_path(home)])


def _this_host(tailscaled_socket: str | None) -> tuple[str, str, str]:
    """This host's tailnet IPv4, DNS name and owner login, from tailscaled."""
    client = TailscaleWhois((tailscaled_socket,) if tailscaled_socket else TAILSCALED_SOCKETS)
    try:
        ip = next((a for a in client.self_ips() if ipaddress.ip_address(a).version == 4), None)
        ident = client.lookup(ip) if ip else None
    except (OSError, ValueError) as exc:
        raise InstallError(f"cannot ask tailscaled: {exc}. Is Tailscale up? --tailscaled-socket names another socket") from None
    if ip is None or ident is None or not ident.node:
        raise InstallError("tailscaled reports no tailnet IPv4 address and name for this host; is Tailscale up?")
    if ident.tags or not ident.user:
        raise InstallError("this host is tagged, so no tailnet login owns it; set it up by hand and list the users "
                           "(docs/operations/terminal-gateway.md)")
    return ip, ident.node.lower(), ident.user


def _address(name: str, port: int) -> str:
    return name if port == DEFAULT_PORT else f"{name}:{port}"


def _link(address: str) -> str:
    return f"herdr://add?address={quote(address, safe='')}"


def _linger_note(out: TextIO) -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    try:
        linger = subprocess.run(["loginctl", "show-user", user, "--property=Linger", "--value"],
                                capture_output=True, text=True, timeout=15, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        linger = ""
    if linger == "yes":
        return
    state = f"off for {user}" if linger == "no" else f"unknown for {user} (loginctl did not answer); if it is off"
    print(f"Note: linger is {state}: the service ends when you log out. To keep it running: "
          f"loginctl enable-linger {user} (install does not change it).", file=out)


def install(home: Path, *, platform: str | None = None, allow_typing: Sequence[str] = (), port: int = DEFAULT_PORT,
            yes: bool = False, dry_run: bool = False, force: bool = False, tailscaled_socket: str | None = None,
            command: list[str] | None = None, activate: bool = True, stdin: TextIO | None = None,
            out: TextIO | None = None) -> None:
    """Set up and start the service. ``activate=False`` writes and checks but never calls systemd (tests)."""
    _require_linux(platform)
    out, stdin = out or sys.stdout, stdin or sys.stdin
    config_path, unit_path = _config_path(home), _unit_path(home, UNIT)
    if _live_config_has_section(home):
        raise InstallError("your config already has a terminal_gateway section; install does not merge with it. "
                           "Keep running it by hand, or remove the section and run install again")
    ip, name, login = _this_host(tailscaled_socket)
    herdr = shutil.which("herdr")
    if not herdr:
        raise InstallError("herdr is not on PATH")
    # Also what is empty or default: ``serve`` merges this over ``config.yaml``, where a later ``control_nodes`` would allow typing.
    section: dict[str, object] = {
        "bind": ip, "port": port, "users": [login], "control_nodes": sorted({d.strip().lower().rstrip(".") for d in allow_typing}),
        "hosts": [name], "origins": [], "herdr_bin": str(Path(herdr).absolute())}
    if tailscaled_socket:
        section["tailscaled_socket"] = tailscaled_socket
    try:
        cfg = parse_config(section, state_dir=home)
    except GatewayConfigError as exc:
        raise InstallError(str(exc)) from None

    command = command or default_command()
    environment = {"HERDR_ENGINEERING_CONFIG": str(config_path)}
    if state := os.environ.get("HERDR_ENGINEERING_STATE"):
        environment["HERDR_ENGINEERING_STATE"] = str(Path(state).absolute())
    config_text = _stamp(yaml.safe_dump({"terminal_gateway": section}, sort_keys=False))
    unit_text = _stamp(_UNIT_TEXT.format(
        environment="\n".join(f"Environment={_systemd_quote(f'{k}={v}')}" for k, v in environment.items()),
        command=" ".join(_systemd_quote(part) for part in [*command, "terminal-gateway", "serve"])))
    targets = ((config_path, config_text, 0o600), (unit_path, unit_text, 0o644))
    if not force:
        for path, text, _ in targets:
            if _state(path) in ("edited", "foreign") and path.read_text(errors="replace") != text:
                raise InstallError(f"{path} was edited or not written by install; --force overwrites it")

    print(f"Other devices on your tailnet will be able to open terminals on this computer:\n"
          f"  address: {ip} ({name}), port {cfg.port}\n"
          f"  watch:   every device signed in as {login} may see every Herdr pane\n"
          + (f"  type:    {', '.join(sorted(cfg.control_nodes))}: FULL SHELL ACCESS as this user\n" if cfg.control_nodes
             else "  type:    nobody (watch-only)\n"), file=out)
    if dry_run:
        for path, text, _ in targets:
            print(f"--- {path}\n{text}", file=out)
        print("Dry run: nothing was changed.", file=out)
        return
    if activate and not _has_systemd_user_bus():
        raise InstallError("no systemd user services here (systemctl --user does not answer); nothing was changed")
    if activate:
        _require_free_port(ip, cfg.port)
    if not yes:
        if not stdin.isatty():
            raise InstallError("not asking without a terminal; pass --yes to accept what is listed above")
        print("Continue? [y/N] ", end="", file=out, flush=True)
        if stdin.readline().strip().lower() not in ("y", "yes"):
            raise InstallError("not confirmed; nothing was changed")

    previous = config_path.read_text(errors="replace") if config_path.exists() else None
    _write(config_path, config_text, 0o600)
    check = subprocess.run([*command, "terminal-gateway", "check"], env={**os.environ, **environment}, cwd=home,
                           capture_output=True, text=True, timeout=60, check=False)
    if check.returncode != 0:
        if previous is None:
            config_path.unlink()
        else:
            _write(config_path, previous, 0o600)
        raise InstallError(f"check failed, so nothing was enabled:\n{(check.stdout + check.stderr).strip()}")
    _write(unit_path, unit_text, 0o644)
    if activate:
        # restart, not start: an earlier run may have written a narrower config that the running service never read
        for args in (("daemon-reload",), ("enable", UNIT), ("restart", UNIT)):
            if (done := _systemctl(*args)).returncode != 0:
                raise InstallError(f"systemctl --user {' '.join(args)} failed: {done.stderr.strip()}")
        _wait_until_up(ip, cfg.port)
    address = _address(name, cfg.port)
    print(f"Installed{' and started' if activate else ''}.\naddress: {address}\n{_link(address)}", file=out)
    _linger_note(out)


def uninstall(home: Path, *, platform: str | None = None, force: bool = False, activate: bool = True,
              out: TextIO | None = None) -> None:
    """Stop the service and remove the two files install wrote. Edited ones are kept unless ``force``."""
    _require_linux(platform)
    out = out or sys.stdout
    config_path, unit_path = _config_path(home), _unit_path(home, UNIT)
    unit_state = _state(unit_path)
    if unit_state == "foreign":
        print(f"{unit_path} was not written by install; it and its service are left alone.", file=out)
    elif unit_state != "absent" and activate:
        if (done := _systemctl("disable", "--now", UNIT)).returncode != 0:
            raise InstallError(f"could not stop {UNIT}, so nothing was removed: {done.stderr.strip()}")
    removed = False
    for path in (unit_path, config_path):
        state = _state(path)
        if state == "ours" or (state == "edited" and force):
            path.unlink()
            removed = True
            print(f"removed {path}", file=out)
        elif state == "edited":
            print(f"kept {path}: it was edited; --force removes it", file=out)
        elif state == "foreign" and path == config_path:
            print(f"kept {path}: install did not write it", file=out)
    if removed and activate and unit_state != "foreign":
        _systemctl("daemon-reload")
    if not removed:
        print("Nothing was removed.", file=out)


def listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def _running() -> bool:
    return _systemctl("is-active", "--quiet", UNIT).returncode == 0


def _require_free_port(host: str, port: int) -> None:
    if listening(host, port) and not _running():
        raise InstallError(f"something else already listens on {host}:{port}, perhaps a gateway started by hand; "
                           "stop it or choose another --port. Nothing was changed")


def _wait_until_up(host: str, port: int, seconds: float = 15) -> None:
    end = time.monotonic() + seconds
    while not (_running() and listening(host, port)):
        if time.monotonic() > end:
            raise InstallError(f"the service was enabled but did not come up on {host}:{port}: "
                               f"journalctl --user -u {UNIT} says why; `terminal-gateway uninstall` removes it")
        time.sleep(0.5)


def _installed_config(home: Path) -> GatewayConfig | None:
    path = _config_path(home)
    if not path.exists():
        return None
    try:
        return parse_config(load_config([path]).get("terminal_gateway"), state_dir=home)
    except (GatewayConfigError, yaml.YAMLError, ValueError) as exc:
        raise InstallError(f"{path}: {exc}") from None


def status(home: Path, *, platform: str | None = None, out: TextIO | None = None) -> int:
    """0 when the service is configured, running and listening, else 1."""
    _require_linux(platform)
    out = out or sys.stdout
    report = io.StringIO()
    cfg = _installed_config(home)
    configured = cfg is not None and _unit_path(home, UNIT).exists()
    running = configured and _running()
    listens = cfg is not None and listening(cfg.bind, cfg.port)
    for label, value in (("configured", configured), ("running", running), ("listening", listens)):
        print(f"{label}: {'yes' if value else 'no'}", file=report)
    if _live_config_has_section(home):
        print("Note: your config also has a terminal_gateway section. The service ignores its users, "
              "control_nodes, hosts, origins and address, but takes other settings, such as TLS, from it.", file=report)
    if cfg is not None:
        address = _address(min(cfg.hosts, default=cfg.bind), cfg.port)
        print(f"typing: {', '.join(sorted(cfg.control_nodes)) or 'nobody (watch-only)'}\n"
              f"address: {address}\n{_link(address)}", file=report)
        _linger_note(report)
    print(report.getvalue(), end="", file=out)
    return 0 if configured and running and listens else 1
