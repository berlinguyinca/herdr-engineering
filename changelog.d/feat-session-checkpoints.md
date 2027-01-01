### Add: restore a Claude Code or Codex conversation to before a message from the terminal app

- Why: the app can show per-message checkpoints (herdr-ios#39) but no gateway could list or restore them (#1237).
- With `checkpoint_restore` and `review_roots` set, the session review lists the messages with what each turn changed.
  A restore opens the earlier conversation in a new tab and keeps the original. Claude Code's files can be restored too,
  only when asked, after the present ones are saved; `.../undo` puts them back.
- Codex restores the conversation only. pi and opencode answer that restore is unavailable, with the reason.
  See `docs/operations/terminal-gateway.md`.
