"""``herdr-eng terminal-gateway setup``: check, install, show the link as a QR code, ask who may type. This module imports
neither aiohttp nor segno at the top, so that it can say that they are missing."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, TextIO

from . import terminal_gateway_identity as identity

EXTRA_MODULES = ("aiohttp", "segno")
_REPOSITORY = "git+https://github.com/berlinguyinca/herdr-engineering"


def extra_command() -> str:
    """How to add the extra to this very Python: the package is not on PyPI."""
    checkout = Path(__file__).resolve().parents[1]
    what = (
        f"-e '{checkout}[terminal-gateway]'"
        if (checkout / "pyproject.toml").is_file()
        else f"'herdr-engineering[terminal-gateway] @ {_REPOSITORY}'"
    )
    return f"{sys.executable} -m pip install {what}"


def qr_text(text: str) -> str:
    """A QR code in half blocks. Both colours are set, so it is dark on light on any terminal theme."""
    import segno

    rows = [list(row) for row in segno.make(text, error="m", micro=False).matrix_iter(border=4)]
    if len(rows) % 2:
        rows.append([0] * len(rows[0]))
    colour = {0: 231, 1: 16}
    return "".join(
        "".join(
            f"\x1b[38;5;{colour[top]};48;5;{colour[bottom]}m▀"
            for top, bottom in zip(*pair, strict=True)
        )
        + "\x1b[0m\n"
        for pair in zip(rows[::2], rows[1::2], strict=True)
    )


def _herdr_problem() -> str | None:
    found = shutil.which("herdr")
    if not found:
        return "Herdr is not installed or not on your PATH. Install it from https://herdr.dev, then run setup again."
    try:
        done = subprocess.run(
            [found, "status", "server", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        running = json.loads(done.stdout).get("running") is True
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        running = False
    return None if running else "Herdr is not running. In another terminal, start it: herdr"


def _extra_problem() -> str | None:
    missing = [name for name in EXTRA_MODULES if importlib.util.find_spec(name) is None]
    return f"{' and '.join(missing)} is not installed. Run: {extra_command()}" if missing else None


def _tailscale(socket_path: str | None) -> tuple[dict[str, Any] | None, str | None, str]:
    """The status answer, or what is wrong, and where it was asked."""
    source = identity.tailscale_source(socket_path)
    app = isinstance(source, identity.TailscaleApp)
    where = "the Tailscale app" if app else "tailscaled"
    try:
        status = source.status()
    except (OSError, ValueError) as exc:
        if app:
            return (
                None,
                (
                    f"The Tailscale app does not say who is who ({exc}). Open the app, sign in, and check: "
                    f"{identity.APP_CLI} status"
                ),
                where,
            )
        hint = (
            "sudo tailscale up"
            if identity.PLATFORM.startswith("linux")
            else "open Tailscale and sign in; with the open-source one: sudo brew services start tailscale && sudo tailscale up"
        )
        return None, f"Cannot ask tailscaled ({exc}). Is Tailscale installed and up? {hint}", where
    if status.get("BackendState") != "Running":
        return (
            None,
            f"Tailscale is not up (state: {status.get('BackendState')}). Run: tailscale up",
            where,
        )
    me = status.get("Self") or {}
    if me.get("Tags") or not ((status.get("User") or {}).get(str(me.get("UserID"))) or {}).get(
        "LoginName"
    ):
        return (
            None,
            (
                "This computer is tagged in Tailscale, so no login owns it. List who may watch in a file and run: "
                "herdr-eng terminal-gateway install --config FILE (docs/operations/terminal-gateway.md)"
            ),
            where,
        )
    return status, None, where


def setup(
    home: Path,
    *,
    yes: bool = False,
    platform: str | None = None,
    tailscaled_socket: str | None = None,
    command: list[str] | None = None,
    activate: bool = True,
    stdin: TextIO | None = None,
    out: TextIO | None = None,
) -> int:
    """0 when the gateway is set up, else 1. Without a terminal and ``yes`` nothing is changed."""
    out, stdin = out or sys.stdout, stdin or sys.stdin
    if tailscaled_socket:  # the service does not run in this folder
        tailscaled_socket = os.path.abspath(tailscaled_socket)

    def check(label: str, problem: str | None) -> bool:
        print(f"{'MISSING' if problem else 'ok':<8}{problem or label}", file=out)
        return not problem

    def stop() -> int:
        print("Nothing was changed. Put right what is missing and run setup again.", file=out)
        return 1

    ready = check("Herdr is running", _herdr_problem())
    ready = check("the terminal-gateway extra is installed", _extra_problem()) and ready
    status, problem, where = _tailscale(tailscaled_socket)
    ready = (
        check(f"Tailscale is up and this computer is signed in (asked {where})", problem) and ready
    )
    if not ready or status is None:
        return stop()

    from . import terminal_gateway_install as service

    try:
        manager = service._service(home, platform, None)
        config = service._config_path(home)
        have = config.exists() and manager.path.exists()
        cfg = service._installed_config(home, None) if have else None
        up = cfg is not None and manager.running() and service.listening(cfg.bind, cfg.port)
        if not have:
            ip = next((a for a in status["Self"].get("TailscaleIPs") or () if "." in a), None)
            taken = (
                activate
                and ip
                and service.listening(ip, service.DEFAULT_PORT)
                and not manager.running()
            )
            if not check(
                f"port {service.DEFAULT_PORT} is free",
                taken
                and (
                    f"Port {service.DEFAULT_PORT} is taken. Stop what listens there, or install on another one: "
                    "herdr-eng terminal-gateway install --port 29991"
                )
                or None,
            ):
                return stop()
        options: dict[str, Any] = {
            "platform": platform,
            "command": command,
            "activate": activate,
            "yes": yes,
            "stdin": stdin,
            "out": out,
        }
        if up:
            print("Already installed and running; its settings stay as they are.", file=out)
        elif have:  # from its own file, so that nothing in it changes
            service.install(home, config=config, **options)
        else:
            service.install(home, tailscaled_socket=tailscaled_socket, **options)
    except service.InstallError as exc:
        print(str(exc), file=out)
        return 1

    cfg = service._installed_config(home, None)
    assert cfg is not None
    address = service._address(min(cfg.hosts, default=cfg.bind), cfg.port)
    if up:
        print(f"address: {address}\n{service._link(address)}", file=out)
    if out.isatty():
        print(
            f"Scan with the camera of your iPhone or iPad, which needs the app and Tailscale:\n{qr_text(service._link(address))}",
            file=out,
        )
    _ask_typing(
        home,
        service,
        cfg,
        status,
        platform=platform,
        command=command,
        activate=activate,
        ask=not yes and stdin.isatty(),
        stdin=stdin,
        out=out,
    )
    return 0


def _ask_typing(
    home: Path,
    service: Any,
    cfg: Any,
    status: dict[str, Any],
    *,
    ask: bool,
    stdin: TextIO,
    out: TextIO,
    **options: Any,
) -> None:
    print(
        f"May type now: {', '.join(sorted(cfg.control_nodes)) or 'nobody (watch-only)'}", file=out
    )
    mine = [
        d
        for d in identity.devices(status)
        if d.os in ("iOS", "android") and d.login in cfg.users and d.name not in cfg.control_nodes
    ]
    later = "Allow one later with: herdr-eng terminal-gateway allow DEVICE"
    if not ask or not mine:
        print(later, file=out)
        return
    print(
        "\nYour phones and tablets. A device that may type has FULL SHELL ACCESS to this computer as you:\n"
        + "".join(
            f"  {i}) {d.name}{'' if d.online else '  (offline)'}\n" for i, d in enumerate(mine, 1)
        )
        + "Which may type? Numbers, or Enter for none: ",
        end="",
        file=out,
        flush=True,
    )
    words = stdin.readline().replace(",", " ").split()
    numbers = {str(i): d.name for i, d in enumerate(mine, 1)}
    if not words or any(w not in numbers for w in words):
        print(f"Nobody was added. {later}", file=out)
        return
    try:
        service.set_typing(
            home, [numbers[w] for w in words], add=True, stdin=stdin, out=out, **options
        )
    except service.InstallError as exc:
        print(f"{exc}\n{later}", file=out)
