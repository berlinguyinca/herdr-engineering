"""``herdr-eng terminal-gateway install|allow|disallow|uninstall|status``: the gateway as a service of the user: systemd on Linux,
a LaunchAgent on macOS.

Install writes two files and nothing else: a config of its own (never the user's ``config.yaml``) and a unit or plist that
points ``HERDR_ENGINEERING_CONFIG`` at it. Each carries a hash of its body, so that a hand-edited file is
recognised and neither overwritten nor removed without ``--force``. ``name`` keeps a second gateway apart from the first.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import os
import plistlib
import pwd
import re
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

from .build_hygiene import (
    _has_systemd_user_bus,
    _systemd_quote,
    _unit_path,
    default_command,
    reload_launchd_job,
)
from .config import load_config
from .terminal_gateway import (
    DEFAULT_PORT,
    GatewayConfig,
    GatewayConfigError,
    parse_config,
)
from .terminal_gateway_identity import devices, tailscale_source
from .terminal_gateway_setup import extra_command, qr_text

_HEADER = "# Written by `herdr-eng terminal-gateway install`; body sha256:"
_XML = '<?xml version="1.0" encoding="UTF-8"?>\n'  # must stay the first line of a plist
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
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


def _run(*argv: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


class _Systemd:
    def __init__(self, home: Path, suffix: str) -> None:
        self.unit = f"herdr-eng-terminal-gateway{suffix}.service"
        self.path = _unit_path(home, self.unit)
        self.why_down = f"journalctl --user -u {self.unit}"

    def text(self, environment: dict[str, str], command: Sequence[str]) -> str:
        return _stamp(
            _UNIT_TEXT.format(
                environment="\n".join(
                    f"Environment={_systemd_quote(f'{k}={v}')}" for k, v in environment.items()
                ),
                command=" ".join(_systemd_quote(part) for part in command),
            )
        )

    def missing(self) -> str | None:
        return (
            None
            if _has_systemd_user_bus()
            else "no systemd user services here (systemctl --user does not answer)"
        )

    def start(self) -> None:
        # restart, not start: an earlier run may have written a narrower config that the running service never read
        for args in (("daemon-reload",), ("enable", self.unit), ("restart", self.unit)):
            if (done := _run("systemctl", "--user", *args)).returncode != 0:
                raise InstallError(
                    f"systemctl --user {' '.join(args)} failed: {done.stderr.strip()}"
                )

    def stop(self) -> None:
        if (done := _run("systemctl", "--user", "disable", "--now", self.unit)).returncode != 0:
            raise InstallError(
                f"could not stop {self.unit}, so nothing was removed: {done.stderr.strip()}"
            )

    def removed(self) -> None:
        _run("systemctl", "--user", "daemon-reload")

    def running(self) -> bool:
        return _run("systemctl", "--user", "is-active", "--quiet", self.unit).returncode == 0

    def note(self, out: TextIO) -> None:
        user = pwd.getpwuid(os.getuid()).pw_name
        linger = _run("loginctl", "show-user", user, "--property=Linger", "--value").stdout.strip()
        if linger == "yes":
            return
        state = (
            f"off for {user}"
            if linger == "no"
            else f"unknown for {user} (loginctl did not answer); if it is off"
        )
        print(
            f"Note: linger is {state}: the service ends when you log out, and after a reboot it starts only when you log in. "
            f"To keep it running: loginctl enable-linger {user} (install does not change it).",
            file=out,
        )


class _Launchd:
    def __init__(self, home: Path, suffix: str) -> None:
        self.label = f"com.herdr-engineering.terminal-gateway{suffix.replace('-', '.', 1)}"
        self.path = home / "Library/LaunchAgents" / f"{self.label}.plist"
        self.log = home / "Library/Logs" / f"herdr-eng-terminal-gateway{suffix}.log"
        self.domain = f"gui/{os.getuid()}"
        self.why_down = str(self.log)

    def text(self, environment: dict[str, str], command: Sequence[str]) -> str:
        return _stamp(
            plistlib.dumps(
                {
                    "Label": self.label,
                    "ProgramArguments": list(command),
                    "EnvironmentVariables": environment,
                    "RunAtLoad": True,
                    "KeepAlive": {"SuccessfulExit": False},
                    "ThrottleInterval": 10,
                    "Umask": 0o077,
                    "ProcessType": "Interactive",  # what somebody types waits for it
                    "StandardOutPath": str(self.log),
                    "StandardErrorPath": str(self.log),
                },
                sort_keys=False,
            ).decode()
        )

    def missing(self) -> str | None:
        return (
            None
            if _run("launchctl", "print", self.domain).returncode == 0
            else "you are not logged in on this Mac's screen, which a LaunchAgent needs"
        )

    def start(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        _run("launchctl", "enable", f"{self.domain}/{self.label}")
        try:
            reload_launchd_job(self.domain, self.label, self.path)
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallError(f"launchd did not take {self.path}: {exc}") from None

    def stop(self) -> None:
        target = f"{self.domain}/{self.label}"
        if (loaded := _run("launchctl", "print", target).returncode) == 127:
            raise InstallError("could not ask launchctl, so nothing was removed")
        if loaded != 0:
            return
        done = _run("launchctl", "bootout", target)
        end = time.monotonic() + 15  # bootout returns before the service has ended
        while _run("launchctl", "print", target).returncode == 0:
            if time.monotonic() > end:
                raise InstallError(
                    f"could not stop {self.label}, so nothing was removed: {done.stderr.strip()}"
                )
            time.sleep(0.5)

    def removed(self) -> None:
        pass

    def running(self) -> bool:
        return (
            re.search(
                r"^\tstate = running$",
                _run("launchctl", "print", f"{self.domain}/{self.label}").stdout,
                re.MULTILINE,
            )
            is not None
        )

    def note(self, out: TextIO) -> None:
        print(
            "Note: macOS starts it when you log in, not before: after a restart, log in once.",
            file=out,
        )


def _service(home: Path, platform: str | None, name: str | None) -> _Systemd | _Launchd:
    platform = platform or sys.platform
    if name is not None and not _NAME.fullmatch(name):
        raise InstallError("a name is up to 32 lower-case letters, digits and '-'")
    suffix = f"-{name}" if name else ""
    if platform == "darwin":
        return _Launchd(home, suffix)
    if platform.startswith("linux"):
        return _Systemd(home, suffix)
    raise InstallError(
        f"only Linux with systemd user services and macOS are supported, not {platform}"
    )


def _config_path(home: Path, name: str | None = None) -> Path:
    return home / f".config/herdr-engineering/terminal-gateway{f'-{name}' if name else ''}.yaml"


def _stamp(body: str) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    if body.startswith(_XML):
        return f"{_XML}<!-- {_HEADER}{digest} -->\n{body.removeprefix(_XML)}"
    return f"{_HEADER}{digest}\n{body}"


def _state(path: Path) -> str:
    """``absent``; ``ours`` (as written); ``edited`` (written by install, then changed); ``foreign``."""
    if not path.exists():
        return "absent"
    text = path.read_text(errors="replace")
    start, rest = (_XML, text.removeprefix(_XML)) if text.startswith(_XML) else ("", text)
    if not rest.startswith(f"<!-- {_HEADER}" if start else _HEADER):
        return "foreign"
    return "ours" if text == _stamp(start + rest.partition("\n")[2]) else "edited"


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}")
    with os.fdopen(
        os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8"
    ) as fh:
        os.fchmod(fh.fileno(), mode)
        fh.write(text)
    os.replace(temp, path)


def _live_config_has_section(home: Path) -> bool:
    env = os.environ.get("HERDR_ENGINEERING_CONFIG", "")
    paths = [
        home / ".config/herdr-engineering/config.yaml",
        *(Path(p) for p in env.split(os.pathsep) if p),
    ]
    return "terminal_gateway" in load_config([p for p in paths if p != _config_path(home)])


def _this_host(tailscaled_socket: str | None) -> tuple[str, str, str]:
    """This host's tailnet IPv4, DNS name and owner login, from tailscaled."""
    client = tailscale_source(tailscaled_socket)
    try:
        ip = next((a for a in client.self_ips() if ipaddress.ip_address(a).version == 4), None)
        ident = client.lookup(ip) if ip else None
    except (OSError, ValueError) as exc:
        raise InstallError(
            f"cannot ask tailscaled: {exc}. Is Tailscale up? --tailscaled-socket names another socket"
        ) from None
    if ip is None or ident is None or not ident.node:
        raise InstallError(
            "tailscaled reports no tailnet IPv4 address and name for this host; is Tailscale up?"
        )
    if ident.tags or not ident.user:
        raise InstallError(
            "this host is tagged, so no tailnet login owns it; list the users "
            "in a file for --config (docs/operations/terminal-gateway.md)"
        )
    return ip, ident.node.lower(), ident.user


def _address(name: str, port: int) -> str:
    return name if port == DEFAULT_PORT else f"{name}:{port}"


def _link(address: str) -> str:
    return f"herdr://add?address={quote(address, safe='')}"


def _from_file(path: Path, name: str | None, home: Path) -> dict[str, object]:
    """The ``terminal_gateway`` section of a config written by hand, made independent of where it is run."""
    try:
        section = (yaml.safe_load(path.read_text()) or {}).get("terminal_gateway")
    except (OSError, ValueError, AttributeError, yaml.YAMLError) as exc:
        raise InstallError(f"cannot read {path}: {exc}") from None
    if not isinstance(section, dict):
        raise InstallError(f"{path} has no terminal_gateway section")
    # Said openly, because ``serve`` merges this over ``config.yaml``, whose lists would count where this has none.
    section = {
        **section,
        **{key: section.get(key) or [] for key in ("control_nodes", "hosts", "origins")},
    }
    if not section.get("ssh_host"):
        section["herdr_bin"] = _herdr(str(section.get("herdr_bin") or "herdr"))
    if name and not section.get("audit_log"):
        state = Path(
            os.environ.get("HERDR_ENGINEERING_STATE")
            or home / ".local/share/herdr-engineering/state"
        )
        section["audit_log"] = str(state.absolute() / f"terminal-gateway-{name}.jsonl")
    for key in ("tls_cert", "tls_key", "audit_log", "tailscaled_socket"):
        if (value := section.get(key)) is not None and not str(value).startswith(("/", "~/")):
            raise InstallError(f"{path}: {key} needs a full path")
    return section


def _herdr(command: str) -> str:
    found = shutil.which(os.path.expanduser(command))
    if not found:
        raise InstallError(f"{command} is not on PATH")
    return str(Path(found).absolute())


def install(
    home: Path,
    *,
    platform: str | None = None,
    allow_typing: Sequence[str] = (),
    port: int | None = None,
    yes: bool = False,
    dry_run: bool = False,
    force: bool = False,
    tailscaled_socket: str | None = None,
    config: Path | None = None,
    name: str | None = None,
    command: list[str] | None = None,
    activate: bool = True,
    stdin: TextIO | None = None,
    out: TextIO | None = None,
) -> None:
    """Set up and start the service, with the settings in ``config`` or, without it, those of this host.
    ``activate=False`` writes and checks but never calls systemd or launchd (tests)."""
    service = _service(home, platform, name)
    out, stdin = out or sys.stdout, stdin or sys.stdin
    config_path, unit_path = _config_path(home, name), service.path
    if _live_config_has_section(home):
        raise InstallError(
            "your config already has a terminal_gateway section; install does not merge with it. "
            "Keep running it by hand, or remove the section and run install again"
        )
    if config:
        if allow_typing or port is not None or tailscaled_socket:
            raise InstallError(
                "with --config, the file says who may type, the port and tailscaled's socket"
            )
        section = _from_file(config, name, home)
    elif name:
        raise InstallError("--name is for a further gateway and needs its settings: --config")
    else:
        ip, node, login = _this_host(tailscaled_socket)
        # Also what is empty or default: ``serve`` merges this over ``config.yaml``, where a later ``control_nodes`` would allow typing.
        section = {
            "bind": ip,
            "port": DEFAULT_PORT if port is None else port,
            "users": [login],
            "control_nodes": sorted({d.strip().lower().rstrip(".") for d in allow_typing}),
            "hosts": [node],
            "origins": [],
            "herdr_bin": _herdr("herdr"),
        }
        if tailscaled_socket:
            section["tailscaled_socket"] = tailscaled_socket
    try:
        cfg = parse_config(section, state_dir=home)
    except GatewayConfigError as exc:
        raise InstallError(str(exc)) from None

    command = command or default_command()
    # A service's own PATH has no ~/.local/bin or Homebrew; the app offers only the agents found there.
    environment = {
        "HERDR_ENGINEERING_CONFIG": str(config_path),
        "PATH": os.environ.get("PATH", os.defpath),
    }
    if state := os.environ.get("HERDR_ENGINEERING_STATE"):
        environment["HERDR_ENGINEERING_STATE"] = str(Path(state).absolute())
    config_text = _stamp(yaml.safe_dump({"terminal_gateway": section}, sort_keys=False))
    unit_text = service.text(environment, [*command, "terminal-gateway", "serve"])
    targets = ((config_path, config_text, 0o600), (unit_path, unit_text, 0o644))
    if not force:
        for path, text, _ in targets:
            if _state(path) in ("edited", "foreign") and path.read_text(errors="replace") != text:
                raise InstallError(
                    f"{path} was edited or not written by install; --force overwrites it"
                )

    host = min(cfg.hosts, default=cfg.bind)
    print(
        f"Other devices on your tailnet will be able to open terminals on {cfg.ssh_host or 'this computer'}:\n"
        f"  address: {cfg.bind} ({host}), port {cfg.port}\n"
        f"  watch:   every device signed in as {' or '.join(sorted(cfg.users))} may see every Herdr pane\n"
        + (
            f"  type:    {', '.join(sorted(cfg.control_nodes))}: FULL SHELL ACCESS as this user\n"
            if cfg.control_nodes
            else "  type:    nobody (watch-only)\n"
        )
        + f"It writes {config_path}\n     and {unit_path}\n",
        file=out,
    )
    if dry_run:
        for path, text, _ in targets:
            print(f"--- {path}\n{text}", file=out)
        print("Dry run: nothing was changed.", file=out)
        return
    if activate and (problem := service.missing()):
        raise InstallError(f"{problem}; nothing was changed")
    if activate:
        _require_free_port(cfg.bind, cfg.port, service)
    _confirm(yes, stdin, out)
    _write_checked(home, service, config_path, config_text, environment, command)
    _write(unit_path, unit_text, 0o644)
    if activate:
        service.start()
        _wait_until_up(cfg.bind, cfg.port, service)
    address = _address(host, cfg.port)
    print(
        f"Installed{' and started' if activate else ''}.\naddress: {address}\n{_link(address)}",
        file=out,
    )
    service.note(out)


def _confirm(yes: bool, stdin: TextIO, out: TextIO) -> None:
    if yes:
        return
    if not stdin.isatty():
        raise InstallError(
            "not asking without a terminal; pass --yes to accept what is listed above"
        )
    print("Continue? [y/N] ", end="", file=out, flush=True)
    if stdin.readline().strip().lower() not in ("y", "yes"):
        raise InstallError("not confirmed; nothing was changed")


def _write_checked(
    home: Path,
    service: _Systemd | _Launchd,
    path: Path,
    text: str,
    environment: dict[str, str],
    command: Sequence[str],
) -> None:
    """Write the config and run ``check`` on it; put the old one back if that fails."""
    previous = path.read_text(errors="replace") if path.exists() else None
    _write(path, text, 0o600)
    check_env = {**os.environ, **environment}
    if isinstance(service, _Systemd):
        check_env.pop(
            "SSH_AUTH_SOCK", None
        )  # a key that only the agent of this login has would be missing after a reboot
    check = subprocess.run(
        [*command, "terminal-gateway", "check"],
        env=check_env,
        cwd=home,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if check.returncode != 0:
        if previous is None:
            path.unlink()
        else:
            _write(path, previous, 0o600)
        raise InstallError(
            f"check failed, so nothing was changed or enabled:\n{(check.stdout + check.stderr).strip()}"
        )


def _device_to_allow(wanted: str, cfg: GatewayConfig) -> str:
    """The full name of the one device meant, which a login that may watch owns."""
    try:
        known = devices(tailscale_source(cfg.tailscaled_socket).status())
    except (OSError, ValueError) as exc:
        raise InstallError(
            f"cannot ask Tailscale which devices there are, so nothing was changed: {exc}"
        ) from None
    found = [
        d
        for d in known
        if d.name == wanted or ("." not in wanted and d.name.split(".")[0] == wanted)
    ]
    if not found:
        raise InstallError(
            f"Tailscale knows no device {wanted}; `tailscale status` lists them. Nothing was changed"
        )
    if len(found) > 1:
        raise InstallError(
            f"{wanted} is more than one device: {', '.join(d.name for d in found)}. Give the full name"
        )
    device = found[0]
    if device.login is None:
        raise InstallError(
            f"{device.name} is tagged, so no login owns it and it could not type. Nothing was changed"
        )
    if device.login not in cfg.users:
        raise InstallError(
            f"{device.name} belongs to {device.login}, who may not watch here. Nothing was changed"
        )
    return device.name


def set_typing(
    home: Path,
    names: Sequence[str],
    *,
    add: bool,
    platform: str | None = None,
    name: str | None = None,
    yes: bool = False,
    force: bool = False,
    activate: bool = True,
    command: list[str] | None = None,
    stdin: TextIO | None = None,
    out: TextIO | None = None,
) -> None:
    """Add devices to, or take them from, the typing list of an installed gateway. Nothing else in its config changes."""
    service = _service(home, platform, name)
    out, stdin = out or sys.stdout, stdin or sys.stdin
    path = _config_path(home, name)
    if not path.exists() or not service.path.exists():
        raise InstallError(
            "this gateway is not installed; run `herdr-eng terminal-gateway setup` "
            "(for one with --name: install). Nothing was changed"
        )
    for file in (path, service.path):
        if (state := _state(file)) == "foreign":
            raise InstallError(
                f"{file} was not written by install; edit its control_nodes by hand. Nothing was changed"
            )
        if state == "edited" and not force:
            raise InstallError(
                f"{file} was edited; --force changes it all the same. Nothing was changed"
            )
    cfg = _installed_config(home, name)
    assert cfg is not None
    current = set(cfg.control_nodes)
    chosen: set[str] = set()
    for given in names:
        wanted = given.strip().lower().rstrip(".")
        if add:
            chosen.add(wanted if wanted in current else _device_to_allow(wanted, cfg))
            continue
        found = sorted(
            n for n in current if n == wanted or ("." not in wanted and n.split(".")[0] == wanted)
        )
        if len(found) != 1:
            raise InstallError(
                f"{given} is not exactly one of the devices that may type: "
                f"{', '.join(sorted(current)) or 'nobody'}. Nothing was changed"
            )
        chosen.add(found[0])
    new = current | chosen if add else current - chosen
    if new == current:
        print(f"{', '.join(sorted(chosen))} may type already; nothing changed.", file=out)
        return
    before = path.read_text()
    document = yaml.safe_load(before)
    document["terminal_gateway"]["control_nodes"] = sorted(new)
    try:
        parse_config(document["terminal_gateway"], state_dir=home)
    except GatewayConfigError as exc:
        raise InstallError(str(exc)) from None
    machine = cfg.ssh_host or "this computer"
    if add:
        print(
            f"{', '.join(sorted(chosen - current))} will have FULL SHELL ACCESS to {machine} as this user: "
            "whoever holds it can run anything there.",
            file=out,
        )
    else:
        print(
            f"{', '.join(sorted(chosen))} may no longer type on {machine}; watching stays.",
            file=out,
        )
    print(
        f"May type afterwards: {', '.join(sorted(new)) or 'nobody (watch-only)'}\n"
        "A running gateway restarts, which ends its open terminals.",
        file=out,
    )
    _confirm(yes, stdin, out)
    if path.read_text() != before:  # such as a device approved in the app
        raise InstallError(f"{path} changed meanwhile, so nothing was changed; run it again")
    text = _stamp(yaml.safe_dump(document, sort_keys=False))
    if add:
        environment = {"HERDR_ENGINEERING_CONFIG": str(path)}
        _write_checked(home, service, path, text, environment, command or default_command())
    else:  # taking away must work also when something else is broken
        _write(path, text, 0o600)
    if activate and service.running():
        try:
            service.start()
            _wait_until_up(cfg.bind, cfg.port, service)
        except InstallError as exc:
            raise InstallError(
                f"{path} is changed, but the gateway did not restart and may still use the old list: "
                f"{exc}"
            ) from None
        print("Done; the gateway was restarted.", file=out)
    else:
        print("Done. The gateway is not running; the list counts when it starts.", file=out)


def remember_typing(path: Path, node: str, *, state_dir: Path) -> frozenset[str]:
    """Add the device a running gateway approved to the typing list in the file, as it is now, and return that list. Only a file
    exactly as ``install`` or ``allow`` wrote it is changed."""
    try:
        if (state := _state(path)) != "ours":
            raise InstallError(f"{path} is {state}, not as install wrote it")
        document = yaml.safe_load(path.read_text())
        section = document["terminal_gateway"]
        section["control_nodes"] = sorted(
            parse_config(section, state_dir=state_dir).control_nodes | {node.lower().rstrip(".")}
        )
        nodes = parse_config(section, state_dir=state_dir).control_nodes
        _write(path, _stamp(yaml.safe_dump(document, sort_keys=False)), 0o600)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
    ) as exc:  # GatewayConfigError is a ValueError
        raise InstallError(f"{path} was not changed: {exc}") from None
    return nodes


def uninstall(
    home: Path,
    *,
    platform: str | None = None,
    force: bool = False,
    activate: bool = True,
    name: str | None = None,
    out: TextIO | None = None,
) -> None:
    """Stop the service and remove the two files install wrote. Edited ones are kept unless ``force``."""
    service = _service(home, platform, name)
    out = out or sys.stdout
    config_path, unit_path = _config_path(home, name), service.path
    unit_state = _state(unit_path)
    if unit_state == "foreign":
        print(
            f"{unit_path} was not written by install; it and its service are left alone.", file=out
        )
    elif unit_state != "absent" and activate:
        service.stop()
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
        service.removed()
    if not removed:
        print("Nothing was removed.", file=out)


def listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def _require_free_port(host: str, port: int, service: _Systemd | _Launchd) -> None:
    if listening(host, port) and not service.running():
        raise InstallError(
            f"something else already listens on {host}:{port}, perhaps a gateway started by hand; "
            "stop it or choose another --port. Nothing was changed"
        )


def _wait_until_up(host: str, port: int, service: _Systemd | _Launchd, seconds: float = 15) -> None:
    end = time.monotonic() + seconds
    while not (service.running() and listening(host, port)):
        if time.monotonic() > end:
            raise InstallError(
                f"the service was enabled but did not come up on {host}:{port}: "
                f"{service.why_down} says why; `terminal-gateway uninstall` removes it"
            )
        time.sleep(0.5)


def _installed_config(home: Path, name: str | None) -> GatewayConfig | None:
    path = _config_path(home, name)
    if not path.exists():
        return None
    try:
        return parse_config(load_config([path]).get("terminal_gateway"), state_dir=home)
    except (GatewayConfigError, yaml.YAMLError, ValueError) as exc:
        raise InstallError(f"{path}: {exc}") from None


def status(
    home: Path,
    *,
    platform: str | None = None,
    name: str | None = None,
    qr: bool = False,
    out: TextIO | None = None,
) -> int:
    """0 when the service is configured, running and listening, else 1."""
    service = _service(home, platform, name)
    out = out or sys.stdout
    report = io.StringIO()
    cfg = _installed_config(home, name)
    configured = cfg is not None and service.path.exists()
    running = configured and service.running()
    listens = cfg is not None and listening(cfg.bind, cfg.port)
    for label, value in (("configured", configured), ("running", running), ("listening", listens)):
        print(f"{label}: {'yes' if value else 'no'}", file=report)
    if _live_config_has_section(home):
        print(
            "Note: your config also has a terminal_gateway section. The service ignores its users, "
            "control_nodes, hosts, origins and address, but takes other settings, such as TLS, from it.",
            file=report,
        )
    if cfg is not None:
        address = _address(min(cfg.hosts, default=cfg.bind), cfg.port)
        print(
            f"typing: {', '.join(sorted(cfg.control_nodes)) or 'nobody (watch-only)'}\n"
            f"address: {address}\n{_link(address)}",
            file=report,
        )
        if qr:
            try:
                print(qr_text(_link(address)), end="", file=report)
            except ModuleNotFoundError:
                print(f"No QR code without segno. Run: {extra_command()}", file=report)
        service.note(report)
    print(report.getvalue(), end="", file=out)
    return 0 if configured and running and listens else 1
