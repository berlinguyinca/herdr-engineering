"""Live stream retention once PostgreSQL is available for history and paging."""

# Host history includes ordered operator-policy edits and stays whole.
# Only the service and session reducers use projection core append cursors.
CORE_TYPES = frozenset({"service", "session"})
# ci_reports, ci_test_history, ci_performance and ci_log_analysis read the last
# result per run. Keep their latest arrival references for ties on ingest time.
CI_TYPES = frozenset({"ci_report", "ci_observation", "ci_telemetry", "ci_logtests"})
# scheduler_observation and scheduler admission use the latest accepted sample.
# Host history reads telemetry. Keep the bounded telemetry replay window in
# the checkpoint until import_state has applied it, then discard raw duplicates.
SQL_ORDER_TYPES = CORE_TYPES | {"scheduler_observation"}
COMPACT_TYPES = SQL_ORDER_TYPES | CI_TYPES
