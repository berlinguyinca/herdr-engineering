"""The one server-side answer to "may something be started now?" while Emergency STOP exists."""

from __future__ import annotations

import re

import asyncpg

#: An API key of this role may read the STOP state (and so report its launcher's check), nothing else.
STOP_READER = "stop_reader"
#: What the server itself refuses during STOP.
COVERED = (
    "watcher actions",
    "fabric scheduler execution claims",
    "automatic CI fix dispatch",
)
#: Host-side launchers that read STOP when their host sets ``stop_gate: required``. Each counts as covered
#: only while a check from it is on record.
LAUNCHERS = {
    "supervisor-run": "supervisor run --apply",
    "supervisor-dispatch": "supervisor dispatch",
    "supervisor-restart": "supervisor restart",
    "handoff-controller": "handoff successor launches (controller)",
    "handoff-autopilot": "automatic handoff instructions (autopilot hook)",
    "pi-rollout": "Pi rollout restarts",
    "fleet-watch": "fleet-watch self-restarts",
    "collab-spawn": "collab fleet spawns",
    "collab-helper": "collab helpers and summary fixes",
    "assistant-runtime": "collab assistant runtimes",
}
#: What nothing checks.
NOT_COVERED = (
    "terminal gateway launches",
    "autospec and AGAR Slurm launches",
    "a handoff an agent or person launches with herdr-handoff takeover",
    "commands typed by hand in a terminal",
)
#: A check older than this is no longer evidence.
EVIDENCE_DAYS = 7
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_MAX_ROWS = 500


async def record_check(conn: asyncpg.Connection, launcher: str, host: str, state: dict) -> None:
    """Remember that a launcher read STOP. The names are the caller's own, so they are bounded."""
    if launcher not in LAUNCHERS or not _HOST.fullmatch(host):
        return
    await conn.execute(
        """INSERT INTO watcher_stop_check(launcher,host,generation,stopped)
        SELECT $1,$2,$3,$4 WHERE (SELECT count(*) FROM watcher_stop_check) < $5
            OR EXISTS (SELECT 1 FROM watcher_stop_check WHERE launcher=$1 AND host=$2)
        ON CONFLICT (launcher,host) DO UPDATE
        SET checked_at=clock_timestamp(), generation=EXCLUDED.generation, stopped=EXCLUDED.stopped""",
        launcher,
        host,
        state["generation"],
        state["stopped"],
        _MAX_ROWS,
    )


async def recent_checks(conn: asyncpg.Connection) -> list:
    return await conn.fetch(
        """SELECT launcher,host,checked_at,generation FROM watcher_stop_check
        WHERE checked_at > clock_timestamp() - make_interval(days => $1) ORDER BY launcher,host""",
        EVIDENCE_DAYS,
    )


def coverage(checks: list) -> dict:
    """``covered``/``not_covered`` for people, ``launchers`` for programs."""
    launchers, covered, missing = [], list(COVERED), []
    for name, label in LAUNCHERS.items():
        hosts = [
            {
                "host": row["host"],
                "checked_at": row["checked_at"].isoformat(timespec="seconds"),
                "generation": row["generation"],
            }
            for row in checks
            if row["launcher"] == name
        ]
        launchers.append({"launcher": name, "covered": bool(hosts), "hosts": hosts})
        if hosts:
            seen = "; ".join(
                f"{h['host']} checked {h['checked_at']} (generation {h['generation']})"
                for h in hosts
            )
            covered.append(f"{label}, only on: {seen}")
        else:
            missing.append(f"{label}: no STOP check recorded in the last {EVIDENCE_DAYS} days")
    return {"covered": covered, "not_covered": [*missing, *NOT_COVERED], "launchers": launchers}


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
