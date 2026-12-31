### Add: `herdr-eng pipeline record` writes the pipeline session ledger

- Why: the ledger from migration 0079 had no writer, and a session did not name the capacity hold it ran under (#1125).
- One JSON object on stdin records a session start or an event. It only records and starts nothing.
- Exit codes: 0 recorded or identical replay, 1 storage unavailable (safe to retry), 2 invalid input, 3 contradiction.
- An IPv4 address directly after a dot is now refused like any other address.
- Migration 0080 adds the optional `reservation` of a session. Apply it before using the command.
