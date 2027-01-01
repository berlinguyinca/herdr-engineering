"""Tell the operator when someone is waiting for access, so a request never sits unseen.

The people live in the collab service; this reads its pending list over the operator listener (as ``access_api`` does)
and records one in-app assistant notification per waiting person, plus a daily reminder while they still wait. The
text never names the person (a notification can show on a lock screen). Dedupe is the assistant store's key
uniqueness, which is persisted, so a restart never repeats a notification. No push channel exists in this
deployment, so none is used.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from ..collab_agents_client import AgentsError
from ..collab_agents_client import configured_call as collab_call
from .assistant import AssistantError

log = logging.getLogger("herdr.control_plane.access_watch")

TEXT: Final = "Someone is waiting for access"
LINK: Final = "#/access"
DAY: Final = 86400.0


def _since(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def notify_waiting(pending: Sequence[Mapping], notify: Callable[[str, str, str], Awaitable[None]], *,
                         now: float) -> int:
    """Notify once per waiting person (``access-waiting:<uid>``) and, once they have waited a day, daily
    (``access-waiting:<uid>:<utc date>``). ``notify(key, text, link)`` must treat a repeated key as a no-op."""
    today = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    sent = 0
    for row in pending:
        uid = hashlib.sha256(row["user_id"].encode()).hexdigest()[:16]     # the key reaches the dashboard: no id in it
        await notify(f"access-waiting:{uid}", TEXT, LINK)
        sent += 1
        since = _since(row.get("since"))
        if since is not None and now - since >= DAY:
            await notify(f"access-waiting:{uid}:{today}", TEXT, LINK)
            sent += 1
    return sent


# Urgent, because nothing leaves this process: quiet hours would hold a "normal" notice for a digest and then
# dedupe the key, so the reminder would never show.
def operators(server) -> list[tuple[str, str]]:
    """(tenant, user) of each operator who can open the Access page: the open listener, or each operator-role key."""
    users = (["open-listener"] if not server._keys else
             [f"key:{hashlib.sha256(k.encode()).hexdigest()[:12]}" for k, role in server._keys.items() if role == "operator"])
    return [(server.assistant.tenant_for(u), u) for u in users]


async def watch(server, now: float) -> int:
    """One tick: read the pending list and notify every operator. A collab that cannot be reached skips the tick."""
    try:
        pending = collab_call(server.collab_operator_url, "GET", "/admin/users?status=pending")["users"]
    except (AgentsError, KeyError, TypeError) as exc:
        log.warning("access watch: collab pending list unavailable (%s)", type(exc).__name__)
        return 0
    sent = 0
    for tenant, user in operators(server):
        async def notify(key: str, text: str, link: str, tenant=tenant, user=user) -> None:
            server.assistant.notify(tenant_id=tenant, user_id=user, key=key, priority="urgent", text=text, link=link)
        try:
            sent += await notify_waiting(pending, notify, now=now)
        except AssistantError as exc:
            log.warning("access watch: notification refused (%s)", exc)
    return sent
