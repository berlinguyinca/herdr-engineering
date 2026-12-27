"""``herdr-eng terminal-gateway check|serve`` (ADR-0009). Settings come from ``terminal_gateway`` in the machine config."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("terminal-gateway", help="live pane terminals for allowed tailnet users and devices (off until configured)")
    actions = p.add_subparsers(dest="terminal_gateway_command", required=True)
    actions.add_parser("check", help="validate the config and show who may watch and type").set_defaults(func=_cmd)
    actions.add_parser("serve", help="run the gateway in the foreground").set_defaults(func=_cmd)


def _cmd(args: argparse.Namespace) -> int:
    try:
        from .terminal_gateway import Gateway, GatewayConfigError, HerdrError, parse_config, serve
    except ModuleNotFoundError as exc:
        if exc.name != "aiohttp":
            raise
        print("terminal-gateway needs aiohttp: pip install 'herdr-engineering[terminal-gateway]'", file=sys.stderr)
        return 1
    from .config import load_config
    state = Path(os.environ.get("HERDR_ENGINEERING_STATE") or Path.home() / ".local/share/herdr-engineering/state")
    try:
        cfg = parse_config(load_config().get("terminal_gateway"), state_dir=state)
    except GatewayConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.terminal_gateway_command == "check":
        try:
            ident = cfg.lookup(cfg.bind)
            problem = None if ident else f"tailscaled does not know {cfg.bind}; is it this host's tailnet address?"
        except (OSError, ValueError) as exc:
            problem = f"{exc}; without it everybody is denied. Set terminal_gateway.tailscaled_socket if the socket is elsewhere"
        if cfg.ssh_host and not problem:
            try:
                asyncio.run(Gateway(cfg).read_overview())
            except HerdrError as exc:
                problem = f"no overview from {cfg.ssh_host} over ssh ({exc.code}); this must work unattended: ssh {cfg.ssh_host} {cfg.ssh_python} -m herdr_engineering.terminal_gateway_sessions overview {cfg.herdr_bin}"
        print(json.dumps({"ok": problem is None, **({"problem": problem} if problem else {}), "url": f"{'https' if cfg.tls_cert else 'http'}://{f'[{cfg.bind}]' if ':' in cfg.bind else cfg.bind}:{cfg.port}",
                          "may_watch": sorted(cfg.users), "may_type_from": sorted(cfg.control_nodes), "audit_log": str(cfg.audit_log),
                          **({"ssh_host": cfg.ssh_host} if cfg.ssh_host else {})}, indent=2))
        return 1 if problem else 0
    serve(cfg)
    return 0
