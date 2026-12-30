### Changed: Delivery records use repository identity

Tests, builds, reviews and pull requests retain repository references across replay and snapshot import. Delivery ingestion rejects unknown fields before sequence admission. Projection schema 8 requires a fresh checkpoint for checkpoint-required deployments.
