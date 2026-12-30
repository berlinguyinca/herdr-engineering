### Changed: enforce placement quotas per session

Child reservations inherit the session and project of their parent. Configure `session_concurrency_limit` on the scheduler. Queued snapshots with unsupported constraints stay held for reconciliation.
