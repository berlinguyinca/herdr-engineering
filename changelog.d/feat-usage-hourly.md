### Added: Hourly token history

The PostgreSQL control plane saves hourly totals before removing raw requests. Token and mission usage analytics include retained history across restarts. The default history window is 400 days. The raw window remains configurable. Earlier deletions cannot be recovered from the current journal.
