### Fix: automatic handoff works again outside a git repository, and never waives uncommitted work

- Why: #1163 made the controller stop passing `--allow-dirty-source` on the first closing takeover and end the
  chain `source_dirty` before a launch when tracked edits are uncommitted and pushing is not allowed
  (`docs/operations/handoff.md`, step 5). Six tests in `test_handoff_controller_round2.py`, `_round3.py`,
  `_wave2.py` and `_wave3.py` still asserted the earlier waiver (or ran in a directory that is not a repository
  without that being their subject) and were red on `main`.
  #1163 also ended every session whose directory is in no git repository as `source_dirty`, before any takeover.
- What users and agents see now: a session outside any git repository is handed off again, with pushing on or off, and
  its source closes once the successor is confirmed. A worktree whose `.git` points nowhere, or a missing directory,
  still ends `source_dirty`. The tests assert the documented behaviour: a checkpoint that
  could stage nothing, also after a controller restart, and an unfinished merge where pushing is not allowed end
  `handoff.stuck` with reason `source_dirty` and no takeover call; a checkpoint whose push was refused closes the
  source on a second takeover call, which carries `--allow-dirty-source` only after the successor is confirmed. The
  `merge_in_progress` row of the stuck-reason table no longer promises `--allow-dirty-source`.
