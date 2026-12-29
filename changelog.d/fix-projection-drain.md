### Fixed: One checkpoint publication after each drain
Fabric compaction and inspector archiving now publish a projection checkpoint when either `rebuild_checkpoint` or `publish_projection_checkpoint` is true. Set both flags to false to disable this step. Neither job rebuilds or prunes the legacy recovery tables.
