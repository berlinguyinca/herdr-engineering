### Fix: Verify keyboard grants against a fresh overview

Control clients can request a new snapshot with `X-Herdr-Fresh: keyboard` after a keyboard grant.
This avoids releasing queued input based on a snapshot taken before a pane changed sessions.
