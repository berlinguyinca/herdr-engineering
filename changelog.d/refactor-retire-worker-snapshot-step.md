### Changed

The worker no longer reports an unused snapshot stage. The independent snapshot store now serializes PostgreSQL JSON data and includes the first session event during recovery without a saved snapshot.
