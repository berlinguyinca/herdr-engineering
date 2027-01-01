"""A real terminal gateway on a real isolated Herdr, for live-terminal-real.test.mjs. Only the tailnet identity is faked.

usage: live_gateway.py ORIGIN. Prints one JSON line, then serves until stdin closes. It listens on 127.0.0.2 because the
gateway refuses callers with its own address, and the browser calls from 127.0.0.1.
"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from aiohttp import web  # noqa: E402

from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import Gateway, GatewayConfig  # noqa: E402
from tests.handoff_controller_herdr import isolated_herdr  # noqa: E402


async def main(origin: str) -> None:
    with isolated_herdr("live-terminal") as h:
        out = subprocess.run(["herdr", "workspace", "create", "--cwd", str(h.root)], env=h.env, cwd=h.root, capture_output=True,
                             text=True, timeout=20, check=True).stdout
        pane = json.loads(out)["result"]["root_pane"]
        cfg = GatewayConfig(users=frozenset({"a@example.com"}), control_nodes=frozenset({"ipad.t.ts.net"}), bind="127.0.0.2",
                            audit_log=h.root / "audit.jsonl", origins=frozenset({origin}))
        gateway = Gateway(cfg, whois=lambda ip: Identity("a@example.com", (), "ipad.t.ts.net"),
                          env={**h.env, "HERDR_SOCKET_PATH": os.path.relpath(h.root / "s.sock")})
        runner = web.AppRunner(gateway.app())
        await runner.setup()
        await web.TCPSite(runner, cfg.bind, 0).start()
        print(json.dumps({"gateway": f"http://127.0.0.2:{runner.addresses[0][1]}", "terminal_id": pane["terminal_id"]}), flush=True)
        await asyncio.to_thread(sys.stdin.read)
        await runner.cleanup()


asyncio.run(main(sys.argv[1]))
