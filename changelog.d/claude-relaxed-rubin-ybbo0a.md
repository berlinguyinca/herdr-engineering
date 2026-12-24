### Speed: `herdr-eng` starts about five times faster, and `--help` is grouped

- Why: every run built the parser of all 60+ commands, which imported about 240 modules. The managed Claude Code hooks run
  `herdr-eng` before and after each matched tool call, so each such call waited about one second.
- Only the invoked command's parser is built and imported now. Hooks take about 0.1 s instead of about 0.5 s each (measured
  on a 4-core Linux container). Commands, options and per-command help are unchanged; unknown commands and stray arguments are
  still reported against the whole command list.
- `herdr-eng --help` lists the commands under five headings, everyday ones first. Usage lines print `command` instead of
  repeating every command name.

### Fix: automatic handoff works again outside a Git repository

- Why: since #1163 a session in a directory without a repository ended `source_dirty` before any successor was launched,
  because "git cannot tell" counted as uncommitted work.
- With no repository there is nothing to commit or push, so the handoff goes on and the source is closed once the successor
  is confirmed. A damaged repository, or a worktree whose repository moved, still keeps the source open.

### Fix: the flow of a room no longer invents a workspace for some agents

- Why: a generated agent name ends in four characters of the agent id. About one in a hundred is all digits, and the flow
  then read `ext-dana-s-claude-4821` as worker 4821 of a workspace `herd-ext-dana-s-claude`.
- That made the `ui-gates` screenshots of the flow page fail at random, on `main` too.
