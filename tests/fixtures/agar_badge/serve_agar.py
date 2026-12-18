# ruff: noqa: I001, E402
"""Starts a REAL AGAR server (uvicorn, real SQLite, real routes) for the agar-badge tests and prints one JSON line.

Run with the python of an AGAR checkout at origin/main, from that checkout's root:
    python serve_agar.py DATA_DIR
It builds the app the way AGAR's own tests/conftest.py and tests/mcp_client.py do (boot, build_apps, uvicorn on a
loopback port), seeds three agents (owner-claude, owner-codex, owner-pi) with permanent tokens, and serves until stdin closes.
"""
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

from server import auth
from server.auth import Door, TrustTier
from server.config import Settings
from server.db import insert
from server.main import boot, build_apps

data = Path(sys.argv[1])
settings = Settings(_env_file=None, data_dir=data, public_url="https://agar.test", instance_name="badge-test",
                    session_hmac_key="test-key-for-ci-not-for-production-minimum-32-bytes")
db = boot(settings)
with db.transaction() as conn:
    owner = insert(conn, "INSERT INTO people (display_name, username, tier, status) VALUES (?, ?, ?, ?)",
                   ("Owner", "owner", TrustTier.ADMIN.value, "active"))
    tokens = {}
    for name in ("owner-claude", "owner-codex", "owner-pi"):
        agent = insert(conn, "INSERT INTO agents (name, owned_by, trust_tier, status, capabilities) VALUES (?, ?, ?, ?, ?)",
                       (name, owner, TrustTier.WORKER.value, "active", "[]"))
        tokens[name] = auth.mint_token(conn, agent, scopes=auth.allowed_scopes(TrustTier.WORKER),
                                       kind=auth.TokenKind.PERMANENT, room_id=None, expires_at=None, label=None).raw
app = build_apps(settings, db)[Door.TAILNET]
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="on", access_log=False))
server.install_signal_handlers = lambda: None
threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True).start()
while not server.started:
    time.sleep(0.02)
print(json.dumps({"url": f"http://127.0.0.1:{sock.getsockname()[1]}", "tokens": tokens}), flush=True)
sys.stdin.read()
server.should_exit = True
time.sleep(0.5)
