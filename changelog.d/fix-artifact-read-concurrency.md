### Fixed: dashboard access checks during artifact transfers

Artifact listings, permissions, and lifecycle checks use a separate PostgreSQL connection so they can finish while a transfer is busy. These reads and queued transfer requests have bounded waits. An upload already in progress keeps its digest lock through completion.
