### Added: Supervise cooperative watcher operations

The watcher runtime can cancel an in-flight operation on STOP, suspension or an envelope change. Interrupted reservations count against the cap and are reported separately from target failures. No worker or external action is enabled by default.
