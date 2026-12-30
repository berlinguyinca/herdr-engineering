"""Bounded Pi operator reports. Display data only, never a source of authority."""

from __future__ import annotations

import re

_MODES = ("investigation", "implementation", "review", "deployment")
_ENFORCEMENT = ("audit_only", "enforce_diagnostic", "enforce_all")
_REVIEWS = ("ScopeExpansionRequested", "ScopeExpansionResolved", "TaskContractCreated", "TaskContractAmended")


def _revision(value):
    return type(value) is int and 0 < value < 2**53


def _label(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value)


def project(report: object, mission_id: str) -> dict | None:
    """Allowlist fields both before transport and when receiving external ingest."""
    if not isinstance(report, dict) or not mission_id or report.get("missionId") != mission_id:
        return None
    digest = report.get("contractHash")
    if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or report.get("mode") not in _MODES or report.get("enforcement") not in _ENFORCEMENT
            or not _revision(report.get("revision"))):
        return None
    result = {k: report[k] for k in ("missionId", "contractHash", "mode", "enforcement", "revision")}
    for flag in ("truncated", "historyUnavailable"):
        if type(report.get(flag)) is not bool:
            return None
        result[flag] = report[flag]
    for key in ("recentDenials", "recentReviews"):
        rows = report.get(key)
        if not isinstance(rows, list) or len(rows) > 5:
            return None
        result[key] = []
        for row in rows:
            if not isinstance(row, dict) or not _label(row.get("id")):
                return None
            item = {"id": row["id"]}
            if key == "recentDenials":
                if type(row.get("enforced")) is not bool or not _revision(row.get("revision")):
                    return None
                item.update(enforced=row["enforced"], revision=row["revision"])
                optional = ("toolCallId", "rule")
            else:
                if row.get("type") not in _REVIEWS:
                    return None
                item["type"] = row["type"]
                if row.get("resolution") in ("approved", "rejected"):
                    item["resolution"] = row["resolution"]
                optional = ("requestId", "deniedAction")
            item.update({k: row[k] for k in optional if _label(row.get(k))})
            result[key].append(item)
    return result
