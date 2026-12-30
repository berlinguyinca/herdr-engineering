### Changed: verify Pi runtime activation per session

- Rollouts use prepare, reload and receipt status. Unsupported contracts require operator review.
- Recovery uses an idle session with fresh outage evidence. Older plans remain readable and cannot issue a new command. Keep the existing journal for duplicate protection.
