### Fixed: optional resource history expiry

After verifying a backup and reviewing expiry counts, operators can set `control_plane.history_retention_enabled` to true. The periodic sweep expires 24-hour host samples, 30-day resource usage (including journal rows) and 365-day in-memory artifact bytes. It preserves artifact metadata, legal holds, object-store data and operational journals. The setting defaults to false.
