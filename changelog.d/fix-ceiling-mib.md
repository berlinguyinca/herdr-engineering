### Fixed: Inspector memory limit
The inspector now defaults to 128 MiB (134217728 bytes). Existing explicit limits still apply.

To reuse snapshots made with the previous default, set `control_plane.inspector_limits.max_total_bytes` to `128000000` before upgrading. Otherwise, allow time for a full inspector replay and prewarm the projection checkpoint before rollout.
