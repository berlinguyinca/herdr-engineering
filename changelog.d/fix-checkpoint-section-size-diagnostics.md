### Fixed: checkpoint size errors name the oversized section and its size

- Why: `CheckpointInvalid('projection checkpoint section exceeds the decoded byte limit')` did not say which section was too big, so each ~4 h replay attempt taught nothing.
- The error now reads `projection checkpoint section 'repo' exceeds the decoded byte limit (N > LIMIT bytes)`, the whole-capsule error includes the running size, and every checkpoint encode logs one INFO line per section with its decoded bytes. The prewarm JSON `reason` carries the new text.
