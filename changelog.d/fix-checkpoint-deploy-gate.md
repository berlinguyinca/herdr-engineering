### Fixed: Require a compatible checkpoint before deploy prewarm

Deploy prewarm checks PostgreSQL before migrating and refuses an unusable checkpoint by default. The memory cap defaults to 4 GiB. Use `--checkpoint-only --allow-full-replay` to build a checkpoint while the current release serves. Older targets without the compatibility check require explicit `--allow-full-replay`.
