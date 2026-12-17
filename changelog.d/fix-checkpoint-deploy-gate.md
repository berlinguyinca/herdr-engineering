### Fixed: Require a compatible checkpoint before deploy prewarm

Deploy prewarm checks PostgreSQL before migrating, refuses an unusable checkpoint by default, and limits memory to 4 GiB. Operators can explicitly permit full replay with `--allow-full-replay`.
