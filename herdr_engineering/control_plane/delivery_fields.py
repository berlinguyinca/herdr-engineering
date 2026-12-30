"""Accepted delivery reports and the additional fields owned by each projection."""

_RUN_FIELDS = frozenset({"repository", "session_id", "status", "passed", "failed", "skipped",
                         "total", "started_at", "ended_at", "results", "kind"})
DELIVERY_FIELDS = {
    "test_run": _RUN_FIELDS,
    "build": _RUN_FIELDS,
    "review": frozenset({"repository", "session_id", "reviewer", "status", "verdict",
                         "started_at", "completed_at", "pull_request_number"}),
    "review_finding": frozenset({"severity", "summary", "detail", "status", "finding_id"}),
    "pull_request": frozenset({"repository", "number", "url", "status", "branch", "base",
                               "created_at", "merged_at", "closed_at", "title"}),
}


_TIMES = {"created_at", "updated_at"}
_STORED = {
    "test_runs": _RUN_FIELDS | _TIMES | {"test_run_id"},
    "reviews": DELIVERY_FIELDS["review"] | _TIMES | {"review_id", "findings"},
    "pull_requests": DELIVERY_FIELDS["pull_request"] | _TIMES | {"pr_id", "ended_source", "end_count"},
}


def restore_records(delivery: dict, table: str) -> dict:
    """Read only current fields without changing the archived snapshot."""
    fields = _STORED[table]
    return {
        identity: {key: value for key, value in record.items() if key in fields}
        for identity, record in delivery.get(table, {}).items()
    }
