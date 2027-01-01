"""Operator-only Access API: ``/api/v1/access...`` (who may come in through which door, and the operator's decisions).

Every route needs the ``operator`` role. The people and their statuses live in the collab service; this module reaches
its operator listener through the existing ``collab_agents_client`` and adds the two things only the control plane knows:
the lab links a person was invited to, and the links they created (revoked on ``revoke`` only: ``disable`` keeps them).
Emails appear only in these operator-only answers.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Final
from urllib.parse import quote, urlsplit

from ..access_registry import AccessRegistry, AccessSnapshot, Verdict
from ..collab_agents_client import AgentsError
from ..collab_agents_client import configured_call as collab_call
from .artifact_share_api import ShareHTTPError, _call, _share_body

log = logging.getLogger("herdr.control_plane.access_api")

ACTIONS: Final = ("approve", "deny", "disable", "enable", "revoke")
PLAN2: Final = {"assistant": "not available yet"}
_UID: Final = re.compile(r"[\w.@:+-]{1,128}")


class _Fixed(AccessRegistry):
    """The shared door verdict, over a snapshot built from the collab service's current answer instead of the file."""

    def __init__(self, snapshot: AccessSnapshot) -> None:
        super().__init__(path="/nonexistent")
        self._fixed = snapshot

    def snapshot(self) -> AccessSnapshot:
        return self._fixed


def _collab(server, method: str, path: str, body: dict | None = None) -> dict:
    try:
        return collab_call(server.collab_operator_url, method, "/admin" + path, body=body)
    except AgentsError as exc:
        if exc.status is None:
            raise ShareHTTPError(502, "collaboration service unavailable") from None
        message = re.sub(r"^HTTP \d+: ", "", str(exc))
        raise ShareHTTPError(exc.status if exc.status in (400, 404, 409, 429) else 502, message) from None


def _member_web(verdict: Verdict, groups: list[str], member_group: str | None) -> str:
    if verdict is Verdict.BLOCKED:
        return "blocked"
    return "admitted" if verdict is Verdict.ADMIT and member_group in groups else "no"


def _rows(server, overview: dict) -> list[dict]:
    users = overview["users"]
    snapshot = AccessSnapshot(time.time(), overview["operator"], frozenset(overview["trusted_groups"]),
                              {u["user_id"]: u["status"] for u in users})
    door = _Fixed(snapshot)
    invited = _call(server.member_admin, "invited_counts")
    created = _call(server.member_admin, "open_created_counts")
    rows = []
    for u in users:
        email = u.get("email")
        verdict = door.verdict(u["user_id"], u["groups"])
        rows.append({
            "user_id": u["user_id"], "email": email, "status": u["status"], "why": u["why"],
            "requested_via": u.get("requested_via"), "groups": u["groups"], "links_created": created.get(f"member:{u['user_id']}", 0),
            "doors": {"collab": u["status"], "member_web": _member_web(verdict, u["groups"], overview["member_group"]),
                      "lab_links": {"invited_to": invited.get(email.lower(), 0) if email else 0}}})
    return rows


def _overview(server) -> list[dict]:
    return _rows(server, _collab(server, "GET", "/access"))


def _one(server, uid: str) -> dict:
    for row in _overview(server):
        if row["user_id"] == uid:
            return row
    raise ShareHTTPError(404, "not found")


def _list(handler, server) -> None:
    overview = _collab(server, "GET", "/access")
    rows = _rows(server, overview)
    handler._json({"waiting": [r for r in rows if r["status"] == "pending"],
                   "everyone": [r for r in rows if r["status"] != "pending"],
                   "counts": overview["counts"], "roster": overview["roster"], "plan2": PLAN2})


def _show(handler, server, uid: str) -> None:
    row = _one(server, uid)
    log = _collab(server, "GET", "/users/log")["log"]
    handler._json({"row": row, "history": [e for e in log if e.get("user_id") == uid]})


def _decide(handler, server, uid: str, action: str) -> None:
    body = _share_body(handler, {"reason"})
    _collab(server, "POST", f"/users/{quote(uid, safe='')}/{action}", body)
    revoked = 0
    if action == "revoke":
        try:
            revoked = _revoke_links(server, [f"member:{uid}"])
        except Exception:  # noqa: BLE001 - collab already revoked them: say so, and that a repeat finishes the links
            log.exception("access revoke of %s: revoking links failed", uid)
            raise ShareHTTPError(502, "access revoked in collab; revoking links failed \u2014 run revoke again") from None
    handler._json({"row": _one(server, uid), "links_revoked": revoked})


def _revoke_links(server, principals: list[str]) -> int:
    """Their links, served state and bundles first (the shared ``revoke_share``), then a sweep for any left."""
    from .artifact_share_api import revoke_share
    done = 0
    for principal in principals:
        for share in _call(server.member_admin, "open_shares", principal=principal):
            full = _call(server.share_store, "get", share["share_id"]) or share
            revoke_share(server, full, "operator")
            done += 1
    return done + _call(server.member_admin, "revoke_created_by", principals, "operator", "access_revoked")


def enabled(server: Any) -> bool:
    return bool(server.collab_operator_url and server.member_admin is not None and server.share_store is not None
                and server.shares_root is not None)


def route_access(handler, server, parts, resource) -> bool:
    """Handle ``/api/v1/access...``; false for any other path."""
    if resource != "access":
        return False
    if handler._require("operator"):
        return True
    method, n = handler.command, len(parts)
    uid = parts[5] if n >= 6 and parts[4] == "people" else None
    kind = ("list" if method == "GET" and n == 4 else
            "show" if method == "GET" and n == 6 and uid else
            "decide" if method == "POST" and n == 7 and uid and parts[6] in ACTIONS else None)
    if kind is None or (uid is not None and not _UID.fullmatch(uid)):
        handler._deny(404, "not found")
        return True
    if not enabled(server):
        handler._deny(503, "access controls are not enabled")
        return True
    origin = handler.headers.get("Origin")
    if method == "POST" and origin and (urlsplit(origin).netloc != handler.headers.get("Host")
                                         or urlsplit(origin).scheme not in {"http", "https"}):
        handler._deny(403, "cross-origin access change refused")
        return True
    try:
        if kind == "list":
            _list(handler, server)
        elif kind == "show":
            _show(handler, server, uid)
        else:
            _decide(handler, server, uid, parts[6])
    except ShareHTTPError as exc:
        handler._json({"error": exc.message}, exc.status)
    return True
