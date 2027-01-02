"""``herdr-eng terminal-gateway setup|allow|disallow|check|serve|install|uninstall|status`` (ADR-0009). ``check`` and ``serve`` read
``terminal_gateway`` from the machine config; ``install`` writes a config of its own (terminal_gateway_install)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from .errors import InvalidError
from .terminal_gateway_setup import extra_command

_NEEDS_AIOHTTP = f"terminal-gateway needs aiohttp: {extra_command()}"


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "terminal-gateway",
        help="live pane terminals for allowed tailnet users and devices (off until configured)",
    )
    actions = p.add_subparsers(dest="terminal_gateway_command", required=True)
    setup = actions.add_parser(
        "setup",
        help="start here: check what is needed, install, show the link and QR code, ask who may type",
    )
    setup.add_argument(
        "--yes", action="store_true", help="install watch-only without asking anything"
    )
    setup.add_argument(
        "--tailscaled-socket", metavar="PATH", help="tailscaled's socket, if not in the usual place"
    )
    setup.set_defaults(func=_setup_cmd)
    changes = []
    for action, text in (
        ("allow", "let a device type: full shell access to this computer as you"),
        ("disallow", "take typing away from a device"),
    ):
        change = actions.add_parser(action, help=text)
        change.add_argument(
            "device",
            help="its full tailnet name, or the first part of it if only one device has that",
        )
        change.add_argument("--yes", action="store_true", help="do not ask for confirmation")
        change.add_argument(
            "--force", action="store_true", help="also change a config of install's that was edited"
        )
        change.set_defaults(func=_service_cmd)
        changes.append(change)
    actions.add_parser(
        "check", help="validate the config and show who may watch and type"
    ).set_defaults(func=_cmd)
    actions.add_parser("serve", help="run the gateway in the foreground").set_defaults(func=_cmd)
    install = actions.add_parser(
        "install",
        help="set up and start it as a service of yours (systemd or launchd); watch-only by default",
    )
    install.add_argument(
        "--allow-typing",
        action="append",
        default=[],
        metavar="DEVICE",
        help="full tailnet name of a device that may also type (repeatable). This gives the device "
        "full shell access to this computer as you",
    )
    install.add_argument("--port", type=int, help="listen on another port than 29990")
    install.add_argument(
        "--config",
        type=Path,
        metavar="FILE",
        help="take the settings from this file's terminal_gateway section "
        "(tagged host, more users, TLS, a host over SSH); it is copied",
    )
    install.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    install.add_argument(
        "--dry-run", action="store_true", help="print the config and unit; change nothing"
    )
    install.add_argument(
        "--force",
        action="store_true",
        help="overwrite files that were edited or not written by install",
    )
    install.add_argument(
        "--tailscaled-socket", metavar="PATH", help="tailscaled's socket, if not in the usual place"
    )
    install.set_defaults(func=_service_cmd)
    uninstall = actions.add_parser(
        "uninstall", help="stop the service and remove what install wrote"
    )
    uninstall.add_argument(
        "--force", action="store_true", help="also remove files of install's that were edited"
    )
    uninstall.set_defaults(func=_service_cmd)
    status = actions.add_parser(
        "status", help="configured, running and listening? prints the setup link"
    )
    status.add_argument("--qr", action="store_true", help="also show the setup link as a QR code")
    status.set_defaults(func=_service_cmd)
    for command in (install, uninstall, status, *changes):
        command.add_argument(
            "--name", help="a further gateway on this computer, such as one for a host over SSH"
        )


def _setup_cmd(args: argparse.Namespace) -> int:
    from .terminal_gateway_setup import setup

    try:
        return setup(Path.home(), yes=args.yes, tailscaled_socket=args.tailscaled_socket)
    except InvalidError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _service_cmd(args: argparse.Namespace) -> int:
    try:
        from . import terminal_gateway_install as service
    except ModuleNotFoundError as exc:
        if exc.name != "aiohttp":
            raise
        print(_NEEDS_AIOHTTP, file=sys.stderr)
        return 1
    home = Path.home()
    try:
        if args.terminal_gateway_command == "status":
            return service.status(home, name=args.name, qr=args.qr)
        if args.terminal_gateway_command in ("allow", "disallow"):
            service.set_typing(
                home,
                [args.device],
                add=args.terminal_gateway_command == "allow",
                name=args.name,
                yes=args.yes,
                force=args.force,
            )
        elif args.terminal_gateway_command == "uninstall":
            service.uninstall(home, force=args.force, name=args.name)
        else:
            service.install(
                home,
                allow_typing=args.allow_typing,
                port=args.port,
                yes=args.yes,
                config=args.config,
                name=args.name,
                dry_run=args.dry_run,
                force=args.force,
                tailscaled_socket=args.tailscaled_socket,
            )
    except (service.InstallError, InvalidError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _remember(state: Path) -> Callable[[str], frozenset[str]] | None:
    """How an approval is kept: only when the gateway serves one config, exactly as ``install`` wrote it. Merged or hand-written
    settings are never rewritten."""
    from . import terminal_gateway_install as service

    env = os.environ.get("HERDR_ENGINEERING_CONFIG", "")
    paths = (
        [env] if Path(env).is_file() else [p for p in env.split(os.pathsep) if p]
    )  # as load_config reads it
    if len(paths) != 1 or service._state(path := Path(paths[0]).absolute()) != "ours":
        return None
    return lambda node: service.remember_typing(path, node, state_dir=state)


def _cmd(args: argparse.Namespace) -> int:
    try:
        from .terminal_gateway import Gateway, GatewayConfigError, HerdrError, parse_config, serve
    except ModuleNotFoundError as exc:
        if exc.name != "aiohttp":
            raise
        print(_NEEDS_AIOHTTP, file=sys.stderr)
        return 1
    from .config import load_config

    state = Path(
        os.environ.get("HERDR_ENGINEERING_STATE")
        or Path.home() / ".local/share/herdr-engineering/state"
    )
    try:
        cfg = parse_config(load_config().get("terminal_gateway"), state_dir=state)
    except GatewayConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.terminal_gateway_command == "check":
        try:
            ident = cfg.lookup(cfg.bind)
            problem = (
                None
                if ident
                else f"tailscaled does not know {cfg.bind}; is it this host's tailnet address?"
            )
        except (OSError, ValueError) as exc:
            problem = f"{exc}; without an answer everybody is denied. Is Tailscale up? terminal_gateway.tailscaled_socket names a socket elsewhere"
        if cfg.ssh_host and not problem:
            try:
                asyncio.run(Gateway(cfg).read_overview())
            except HerdrError as exc:
                problem = f"no overview from {cfg.ssh_host} over ssh ({exc.code}); this must work unattended: ssh {cfg.ssh_host} {cfg.ssh_python} -m herdr_engineering.terminal_gateway_sessions overview {cfg.herdr_bin}"
        print(
            json.dumps(
                {
                    "ok": problem is None,
                    **({"problem": problem} if problem else {}),
                    "url": f"{'https' if cfg.tls_cert else 'http'}://{f'[{cfg.bind}]' if ':' in cfg.bind else cfg.bind}:{cfg.port}",
                    "may_watch": sorted(cfg.users),
                    "may_type_from": sorted(cfg.control_nodes),
                    "audit_log": str(cfg.audit_log),
                    **({"ssh_host": cfg.ssh_host} if cfg.ssh_host else {}),
                },
                indent=2,
            )
        )
        return 1 if problem else 0
    serve(cfg, _remember(state))
    return 0
