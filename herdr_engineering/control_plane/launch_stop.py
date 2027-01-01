"""The one server-side answer to "may something be started now?" while Emergency STOP exists."""

from __future__ import annotations

import asyncpg

#: What the server itself refuses during STOP, and what it does not yet. Reported by the STOP route.
COVERED = (
    "watcher actions",
    "fabric scheduler execution claims",
    "automatic CI fix dispatch",
)
NOT_COVERED = (
    "collab spawns, helpers, assistant runtimes and summary fixes",
    "supervisor dispatch, restart and run --apply",
    "handoff successor launches",
    "Pi rollout restarts and fleet-watch self-restarts",
    "terminal gateway launches",
    "autospec and AGAR Slurm launches",
    "commands typed by hand in a terminal",
)


class LaunchStopped(PermissionError):
    """Nothing may be claimed: Emergency STOP is engaged."""

    def __init__(self, message: str = "Emergency STOP is engaged; nothing was claimed") -> None:
        super().__init__(message)


class StopStateUnreadable(LaunchStopped):
    """Nothing may be claimed: whether STOP is engaged is unknown."""

    def __init__(
        self, message: str = "Emergency STOP state cannot be read; nothing was claimed"
    ) -> None:
        super().__init__(message)


async def require_launch_allowed(conn: asyncpg.Connection) -> None:
    """Refuse unless STOP is released. Call inside the transaction that records the claim.

    The shared row lock is held until that transaction ends, so engaging STOP (which locks the
    row for update) cannot commit between this check and the claim.
    """
    if not conn.is_in_transaction():
        raise RuntimeError("the STOP check must share the claim's transaction")
    stopped = await conn.fetchval("SELECT stopped FROM watcher_control WHERE singleton FOR SHARE")
    if stopped is None:
        raise StopStateUnreadable
    if stopped:
        raise LaunchStopped
