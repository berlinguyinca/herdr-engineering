### Fix: a contradicting pipeline session start is always reported as a contradiction (#1125)

- Why: `herdr-eng pipeline record` looked up the reservation before the recorded session. Repeating a start with a reservation that does not exist, or is on another cluster, exited 2 (invalid input) instead of 3 (contradiction).
- The session is now compared first. A new session with such a reservation is still refused with exit 2 and records nothing.
