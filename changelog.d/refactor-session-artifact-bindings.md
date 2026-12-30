### Changed: bind uploads and versions directly to sessions

The server records explicit producer, session and workspace evidence. Unsupported binding fields are refused before writes. Existing database rows stay in place, and new bindings do not create unrelated host or parent records.
