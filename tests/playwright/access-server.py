"""Loopback servers for the operator Access page (Playwright).

The browser talks to the production handlers: a real ``CollabService`` behind its real operator listener, and the real
control-plane web handler (``access_api`` routing, operator-only role check, same-origin check, door verdicts) that
reaches it through ``collab_operator_url``. Only the share rows are in memory (``MemberAdminFixture`` serves the three
counts/lists ``access_api`` reads, ``LinkStore`` the two ``ShareStore`` calls revoke uses), as in artifact-members-server.py.

API keys: ``op-key`` is an operator, ``view-key`` a viewer. Stdout carries ``PORT=n``.
People: bob and dave wait; carol was approved by the operator; lab is trusted by group and created two live links.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from herdr_engineering.control_plane.api import ControlPlaneServer  # noqa: E402
from herdr_engineering.control_plane.artifact_shares import ShareError  # noqa: E402
from herdr_engineering.control_plane.collab import ApprovalPolicy, CollabService, FileEventLog  # noqa: E402
from herdr_engineering.control_plane.repo import ControlPlaneRepo  # noqa: E402
from tests.control_plane.test_collab_approval import OpenAuth, who  # noqa: E402

OPERATOR = "op"
GROUP = "local.dev"
_LOCK = threading.RLock()


def _now():
    return datetime.now(UTC)


class State:
    def __init__(self):
        self.shares = {
            f"share_{i}": {"share_id": f"share_{i}", "artifact_id": f"art_{i}", "state": "live", "created_by": owner,
                           "allow_emails": [email], "token_hash": None}
            for i, (owner, email) in enumerate([("member:lab", "bob@example.org"), ("member:lab", "x@example.org"),
                                                ("member:carol", "y@example.org")])}


class MemberAdminFixture:
    def __init__(self, state: State):
        self.state = state

    def sync_call(self, method, *args, **kwargs):
        with _LOCK:
            return getattr(self, "_" + method)(*args, **kwargs)

    def _live(self):
        return [s for s in self.state.shares.values() if s["state"] == "live"]

    def _invited_counts(self):
        out: dict[str, int] = {}
        for s in self._live():
            for email in s["allow_emails"]:
                out[email.lower()] = out.get(email.lower(), 0) + 1
        return out

    def _open_created_counts(self):
        out: dict[str, int] = {}
        for s in self.state.shares.values():
            if s["state"] == "revoked":
                continue
            out[s["created_by"]] = out.get(s["created_by"], 0) + 1
        return out

    def _open_shares(self, *, principal=None, artifact_id=None):
        return [{"share_id": s["share_id"], "token_hash": None} for s in self.state.shares.values()
                if s["state"] != "revoked" and (principal is None or s["created_by"] == principal)]

    def _revoke_created_by(self, principals, actor, reason):
        return 0


class LinkStore:
    def __init__(self, state: State):
        self.state = state

    def sync_call(self, method, *args, **kwargs):
        with _LOCK:
            return getattr(self, "_" + method)(*args, **kwargs)

    def _get(self, share_id):
        s = self.state.shares.get(share_id)
        return dict(s) if s else None

    def _mark_revoked(self, share_id, *, actor):
        s = self.state.shares.get(share_id)
        if s is None:
            raise ShareError("unknown share")
        s.update(state="revoked", revoked_at=_now().isoformat())
        return {k: v for k, v in s.items() if k != "token_hash"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    work = Path(tempfile.mkdtemp(prefix="herdr-access-fixture-"))

    def cleanup(*_args):
        shutil.rmtree(work, ignore_errors=True)
        os._exit(0)

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)
    roster = work / "members.json"
    roster.write_text(json.dumps({"updated": time.time(), "groups": {GROUP: ["lab", OPERATOR]}}))
    svc = CollabService(OpenAuth(), sink=FileEventLog(str(work / "log")), now=time.time, member_group=GROUP,
                        roster_path=roster, roster_group=GROUP, approval=ApprovalPolicy(auto_groups=[GROUP]))
    for name in ("bob", "dave", "carol", "lab"):
        who(svc, name)
    svc.dispatch("POST", ["admin", "users", "carol", "approve"], {}, {}, "", None, operator=OPERATOR)
    port = free_port()
    only = ControlPlaneServer(ControlPlaneRepo(), host="127.0.0.1", port=0, collab=svc, allow_open=True,
                              public_port=0, public_host="127.0.0.1", collab_only=True, collab_require_https=True,
                              operator_port=port, operator_user=OPERATOR, operator_email=f"{OPERATOR}@example.org",
                              operator_hosts=[f"127.0.0.1:{port}"])
    threading.Thread(target=only.serve, daemon=True).start()
    only.wait_until_ready()
    state = State()
    shares_root = work / "shares"
    shares_root.mkdir()
    web = ControlPlaneServer(ControlPlaneRepo(), host="127.0.0.1", port=0, web_root=ROOT / "packages",
                             api_keys={"op-key": "operator", "view-key": "viewer"},
                             share_store=LinkStore(state), shares_root=shares_root,
                             member_admin=MemberAdminFixture(state),
                             collab_operator_url=f"http://127.0.0.1:{only.operator_port}")
    threading.Thread(target=web.serve, daemon=True).start()
    web.wait_until_ready()
    print(f"PORT={web.port}", flush=True)
    try:
        while True:
            time.sleep(1)
    finally:
        cleanup()
