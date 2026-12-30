### Added: Opt-in inspector detail writes and history reads
The default remains journal-only. Optional PostgreSQL writes commit detail and rollups together with the required journal record. History reads merge overlapping pages across the detail table, journal and archive.
