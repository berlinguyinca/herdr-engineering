"""Private issue handoff. No tracker access or worker commands live here."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC
from uuid import UUID, uuid4

import asyncpg

from .watcher_admission import INTERRUPTED, Action

Owners = Mapping[str, tuple[str, str]]
_DIAGNOSIS = {
    "repeated_failure": "Two consecutive attempts, not counting interruptions, ended with the same failure.",
    "cap_exhausted": "The rolling attempt limit was reached.",
}


def _owner(row, owners: Owners) -> str | None:
    # Only the server's reviewed target map can select a destination.
    target = owners.get(row["target"])
    if not isinstance(target, tuple) or len(target) != 2 or row["project"] != target[0]:
        return None
    repo = target[1]
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repo
    ):
        return None
    return repo


async def outstanding(
    conn: asyncpg.Connection, escalation: UUID, owners: Owners
) -> dict[str, str | int | None] | None:
    """Find the delivery to reconcile for a currently open, locally verified target."""
    row = await conn.fetchrow(
        "SELECT * FROM watcher_escalation WHERE escalation_id=$1 AND resolved_at IS NULL",
        escalation,
    )
    if not row or not (repo := _owner(row, owners)):
        return None
    prior = await conn.fetchrow(
        """SELECT r.escalation_id,r.repository,r.marker,r.issue_number
           FROM watcher_issue_receipt r JOIN watcher_escalation e USING(escalation_id)
           WHERE lower(r.repository)=lower($1) AND r.confirmed_closed_at IS NULL
             AND e.project=$2 AND e.target=$3 AND e.reason=$4
             AND e.failure_code IS NOT DISTINCT FROM $5
           ORDER BY r.claimed_at, r.escalation_id LIMIT 1""",
        repo,
        row["project"],
        row["target"],
        row["reason"],
        row["failure_code"],
    )
    if not prior:
        return None
    return {
        "repo": prior["repository"],
        "escalation": str(prior["escalation_id"]),
        "marker": str(prior["marker"]),
        "number": prior["issue_number"],
    }


async def confirm_closed(
    conn: asyncpg.Connection, escalation: UUID, repository: str, number: int
) -> None:
    """Record a closure verified by the trusted delivery adapter. Never infer it from a local release."""
    if type(number) is not int or not 1 <= number < 2**63:
        raise ValueError("invalid issue number")
    if conn.is_in_transaction():
        raise RuntimeError("closure receipts must commit independently")
    found = await conn.fetchval(
        """UPDATE watcher_issue_receipt SET confirmed_closed_at=coalesce(confirmed_closed_at,clock_timestamp())
           WHERE escalation_id=$1 AND lower(repository)=lower($2) AND issue_number=$3
           RETURNING true""",
        escalation,
        repository,
        number,
    )
    if not found:
        raise ValueError("no matching issue receipt")


async def claim(
    conn: asyncpg.Connection, escalation: UUID, owners: Owners
) -> dict[str, str] | None:
    """Return a draft only after committing the one delivery claim. A lost response requires reconciliation."""
    if conn.is_in_transaction():
        raise RuntimeError("issue claims must commit independently")
    async with conn.transaction(isolation="read_committed"):
        row = await conn.fetchrow(
            "SELECT * FROM watcher_escalation WHERE escalation_id=$1 AND resolved_at IS NULL FOR UPDATE",
            escalation,
        )
        if not row or not (repo := _owner(row, owners)):
            return None
        if await outstanding(conn, escalation, owners):
            return None
        marker = await conn.fetchval(
            """INSERT INTO watcher_issue_receipt(escalation_id,repository,marker)
            VALUES ($1,$2,$3) ON CONFLICT(escalation_id) DO NOTHING RETURNING marker""",
            escalation,
            repo,
            uuid4(),
        )
        if not marker:
            return None
        # Include only fixed action names, UTC times and outcomes. Never copy
        # a runtime failure string, a terminal preview or a target identifier.
        attempts = await conn.fetch(
            """SELECT action,admitted_at,finished_at,failure_code
            FROM watcher_attempt WHERE project=$1 AND target=$2 AND admitted_at<=$3
            ORDER BY admitted_at DESC,attempt_id LIMIT 5""",
            row["project"],
            row["target"],
            row["created_at"],
        )
        lines = [
            _DIAGNOSIS[row["reason"]],
            "Automatic remediation is paused. Check the private operator log before resuming.",
            "",
            "Recent attempts on this target (UTC)",
        ]
        for attempt in attempts:
            stamp = attempt["admitted_at"].astimezone(UTC).isoformat(timespec="seconds")
            state = (
                "unsettled"
                if not attempt["finished_at"]
                else "interrupted"
                if attempt["failure_code"] in INTERRUPTED
                else "failed"
                if attempt["failure_code"] is not None
                else "settled"
            )
            lines.append(f"- {stamp}  {Action(attempt['action']).value}  {state}")
        if not attempts:
            lines.append("No prior attempt on this target. Check the shared agent limit.")
        lines.extend(("", f"<!-- herdr-watcher-{marker} -->"))
        return {
            "repo": repo,
            "title": "Investigate paused automated remediation",
            "body": "\n".join(lines),
        }


async def linked(conn: asyncpg.Connection, escalation: UUID, repository: str, number: int) -> None:
    """Bind the observed tracker receipt exactly once, allowing idempotent acknowledgement."""
    if type(number) is not int or not 1 <= number < 2**63:
        raise ValueError("invalid issue number")
    if conn.is_in_transaction():
        raise RuntimeError("issue receipts must commit independently")
    result = await conn.fetchval(
        """UPDATE watcher_issue_receipt SET issue_number=$3,
        linked_at=coalesce(linked_at,clock_timestamp())
        WHERE escalation_id=$1 AND lower(repository)=lower($2) AND (issue_number IS NULL OR issue_number=$3)
        RETURNING true""",
        escalation,
        repository,
        number,
    )
    if not result:
        raise ValueError("no matching open receipt or conflicting issue")
