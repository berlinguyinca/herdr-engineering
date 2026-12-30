### Changed: Fleet rollout and recovery support session-only Pi runtimes

- After berlinguyinca/pi-engineering#749, the rollout still required a legacy resume capability and an empty inventory. That requirement incorrectly reported `bootstrap_required` for newer runtimes.
- The rollout began accepting session-only runtimes without those fields. Older runtimes reporting owned work still needed the matching resume capability at that time.
