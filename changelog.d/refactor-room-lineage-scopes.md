### Changed: Limit contextual lineage to rooms and workspace grants

Operators can restrict each lineage key to a list of rooms. Remove obsolete scope selectors from configuration before upgrading. Unsupported lineage scopes are rejected, and historical unknown labels fail closed. Projection schema 10 requires a fresh checkpoint for checkpoint-required deployments.
