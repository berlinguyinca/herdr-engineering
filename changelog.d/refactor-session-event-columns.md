### Changed: Use current entity and session columns for journal reads and writes

The event store no longer fills or returns the obsolete parent column. Raw historical rows and immutable migrations remain intact. Journal tests now exercise v1, v2 and trace-bearing events against migrated PostgreSQL. Schema 12 requires fresh checkpoints for checkpoint-required deployments.
