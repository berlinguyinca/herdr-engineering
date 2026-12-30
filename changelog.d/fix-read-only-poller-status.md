### Fixed: Keep polling service status checks read-only

Running the retirement script with no arguments, with `status` or with `--dry-run` leaves the installed units alone. Explicit retirement now refuses conflicting actions and disconnected managers and checks the managed units again after changes.
