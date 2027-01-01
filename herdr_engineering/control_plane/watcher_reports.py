"""Operator read models. These do not poll or control the external targets."""

from __future__ import annotations

import json
from datetime import timedelta

from .activity_digest import remediation_digest
from .class_lifecycle import _rebuild, renewal_offers
from .policy_classes import MAX_DIGEST_ROWS, PolicyClassError
from .project_planning import TENANT
from .watcher_admission import INTERRUPTED


async def watcher_digest(conn):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        now = await conn.fetchval("SELECT transaction_timestamp()")
        since = now - timedelta(days=7)
        attempts = await conn.fetch(
            """SELECT audit,failure_code FROM watcher_attempt
            WHERE finished_at IS NOT NULL AND admitted_at >= $1 AND admitted_at <= $2
            ORDER BY admitted_at,settlement_id LIMIT $3""",
            since,
            now,
            MAX_DIGEST_ROWS + 1,
        )
        if len(attempts) > MAX_DIGEST_ROWS:
            return {"available": False, "reason": "weekly audit exceeds report limit"}
        rows = [(json.loads(row["audit"]), row["failure_code"]) for row in attempts]
        names = sorted({entry["class"] for entry, _ in rows})
        changes = await conn.fetch(
            """SELECT * FROM console_policy_change WHERE tenant_id=$1 AND name=ANY($2::text[])
             ORDER BY name,version""",
            TENANT,
            names,
        )
        try:
            policies = [item[0] for item in _rebuild(changes).values()]
        except PolicyClassError:
            return {"available": False, "reason": "inconsistent class history"}
        if len(policies) != len(names):
            return {"available": False, "reason": "missing class history"}
        previous = await conn.fetch(
            """SELECT DISTINCT policy_name,target FROM watcher_attempt
            WHERE finished_at IS NOT NULL AND admitted_at<$1 AND policy_name=ANY($2::text[])""",
            since,
            names,
        )
        try:
            result = remediation_digest(
                rows,
                policies=policies,
                seen_targets={(r["policy_name"], "service:" + r["target"]) for r in previous},
                now=now.timestamp(),
            )
            history = await conn.fetch(
                "SELECT * FROM console_policy_change WHERE tenant_id=$1 ORDER BY name,version",
                TENANT,
            )
            renewals = renewal_offers(history, now)
        except PolicyClassError:
            return {"available": False, "reason": "inconsistent class history"}
        return {
            **result,
            "renewals": renewals,
            "available": True,
            "since": since.isoformat(),
            "as_of": now.isoformat(),
            "basis": "admitted_estimates",
        }


async def _run_budgets(conn, now):
    """Use both admission counters with the last recorded window of each agent-target pair."""
    rows = await conn.fetch(
        # One index lookup per agent-target pair, for the same reason as in watcher_status.
        """WITH RECURSIVE pairs AS (
               (SELECT agent,target FROM watcher_attempt ORDER BY agent,target LIMIT 1)
               UNION ALL
               SELECT n.agent,n.target FROM pairs p CROSS JOIN LATERAL (
                   SELECT a.agent,a.target FROM watcher_attempt a
                   WHERE (a.agent,a.target)>(p.agent,p.target) ORDER BY a.agent,a.target LIMIT 1) n
           ), latest AS (
               SELECT l.* FROM pairs CROSS JOIN LATERAL (
                   SELECT agent,target,attempt_limit,window_seconds,admitted_at
                   FROM watcher_attempt WHERE agent=pairs.agent AND target=pairs.target
                   ORDER BY admitted_at DESC,attempt_id DESC LIMIT 1) l
           ), page AS (
               SELECT * FROM latest ORDER BY admitted_at DESC,agent,target LIMIT 101
           )
           SELECT p.agent,p.target,p.attempt_limit AS "limit",p.window_seconds,
               CASE WHEN p.window_seconds IS NOT NULL AND p.admitted_at<=$1 THEN
                   (SELECT count(*) FROM watcher_attempt a WHERE a.agent=p.agent
                    AND a.admitted_at>$1::timestamptz-p.window_seconds*interval '1 second'
                    AND a.admitted_at<=$1)
               END AS agent_attempts,
               CASE WHEN p.window_seconds IS NOT NULL AND p.admitted_at<=$1 THEN
                   (SELECT count(*) FROM watcher_attempt t WHERE t.target=p.target
                    AND t.admitted_at>$1::timestamptz-p.window_seconds*interval '1 second'
                    AND t.admitted_at<=$1)
               END AS target_attempts
           FROM page p ORDER BY p.admitted_at DESC,p.agent,p.target""",
        now,
    )
    return {
        "available": True,
        "as_of": now.isoformat(),
        "truncated": len(rows) > 100,
        "items": [dict(row) for row in rows[:100]],
    }


async def watcher_status(conn):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        now = await conn.fetchval("SELECT transaction_timestamp()")
        state = await conn.fetchrow(
            "SELECT stopped,generation FROM watcher_control WHERE singleton"
        )
        if not state:
            return {"available": False, "stopped": None}
        rows = await conn.fetch(
            # One index lookup per target. Attempts are never pruned, so do not scan them all.
            """WITH RECURSIVE names AS (
            (SELECT target FROM watcher_attempt ORDER BY target LIMIT 1)
            UNION ALL
            SELECT (SELECT a.target FROM watcher_attempt a WHERE a.target>n.target ORDER BY a.target LIMIT 1)
            FROM names n WHERE n.target IS NOT NULL),
            latest AS (
            SELECT a.* FROM names CROSS JOIN LATERAL (
                SELECT target,action,admitted_at,finished_at,failure_code,expires_at,generation,attempt_limit,
                    window_seconds AS duration
                FROM watcher_attempt WHERE target=names.target
                ORDER BY admitted_at DESC,settlement_id DESC,attempt_id DESC LIMIT 1) a)
            SELECT coalesce(e.target,l.target) AS target,l.action,l.admitted_at,e.reason,d.decision_id,
                l.attempt_limit AS "limit",l.duration AS window_seconds,
                CASE WHEN l.duration IS NOT NULL THEN
                  (SELECT count(*) FROM watcher_attempt h WHERE h.target=l.target
                   AND h.admitted_at>$1::timestamptz-l.duration*interval '1 second' AND h.admitted_at<=$1)
                END AS attempts_in_window,
                CASE WHEN e.target IS NOT NULL THEN 'needs_decision'
                     WHEN l.finished_at IS NULL AND (c.stopped OR c.generation<>l.generation) THEN 'stopped'
                     WHEN l.finished_at IS NULL AND l.expires_at>$1 THEN 'fixing'
                     WHEN l.finished_at IS NULL THEN 'unknown'
                     WHEN l.failure_code=ANY($2::text[]) THEN 'stopped'
                     WHEN l.failure_code IS NOT NULL THEN 'failed'
                     ELSE 'settled' END AS state,
                (SELECT count(*) FROM watcher_attempt w WHERE w.target=coalesce(e.target,l.target)
                   AND w.admitted_at>$1::timestamptz-interval '24 hours') AS attempts
            FROM latest l FULL JOIN (SELECT * FROM watcher_escalation WHERE resolved_at IS NULL) e USING(target)
            LEFT JOIN console_decision d ON d.tenant_id=$3 AND d.source_ref='watcher:'||e.escalation_id::text
            CROSS JOIN watcher_control c
            ORDER BY (e.target IS NOT NULL) DESC,l.admitted_at DESC,coalesce(e.target,l.target) LIMIT 101""",
            now,
            sorted(INTERRUPTED),
            TENANT,
        )
        return {
            **dict(state),
            "run_budgets": await _run_budgets(conn, now),
            "as_of": now.isoformat(),
            "truncated": len(rows) > 100,
            "window_seconds": 86400,
            "targets": [
                {
                    **dict(row),
                    "admitted_at": row["admitted_at"].isoformat() if row["admitted_at"] else None,
                }
                for row in rows[:100]
            ],
        }
