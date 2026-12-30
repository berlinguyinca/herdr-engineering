### Added: short-lived checkpoint jobs

Set `control_plane.checkpoint_publisher` to `job` and restart the worker to isolate periodic and maintenance checkpoint builds. The existing worker mode remains the default. This implements the W2 fallback agreed for #1056 and #1057.
