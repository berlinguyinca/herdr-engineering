### Fixed: recovery window for member-deleted artifacts

Member deletion and discard now start a 30-day recovery window. Housekeeping then removes unreferenced versions and blobs. Legal holds, live or pending shares, and blobs used by other versions remain protected. Older retractions without an explicit purge date remain untouched.
