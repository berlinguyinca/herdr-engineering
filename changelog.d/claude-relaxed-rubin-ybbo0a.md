### Speed: `herdr-eng` starts about five times faster, and `--help` is grouped

- Why: every run built the parser of all 60+ commands, which imported about 240 modules. The managed Claude Code hooks run
  `herdr-eng` before and after each matched tool call, so each such call waited about one second.
- Only the invoked command's parser is built and imported now. Hooks take about 0.1 s instead of about 0.5 s each (measured
  on a 4-core Linux container). Commands, options and per-command help are unchanged; unknown commands and stray arguments are
  still reported against the whole command list.
- `herdr-eng --help` lists the commands under five headings, everyday ones first. Usage lines print `command` instead of
  repeating every command name.

### Fix: the flow of a room no longer invents a workspace for some agents

- Why: a generated agent name ends in four characters of the agent id. About one in a hundred is all digits, and the flow
  then read `ext-dana-s-claude-4821` as worker 4821 of a workspace `herd-ext-dana-s-claude`.
- That made the `ui-gates` screenshots of the flow page fail at random, on `main` too.

### Fix: an interrupted database backup always stops at once and removes its partial file

- Why: a signal that reached `memory-backup.sh` just as it started the dump could be lost. The script then ran until the dump
  ended, or left its `.partial-*` file behind. About 1 in 25 interruptions in that moment went wrong, and
  `test_a_signalled_backup_removes_its_own_partial_file_and_exits_promptly` failed in CI at random.
- The script now repeats the stop until the dump is gone, and finds its partial file by name. Backups are otherwise unchanged.
