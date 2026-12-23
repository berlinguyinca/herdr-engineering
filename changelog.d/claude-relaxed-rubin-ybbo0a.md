### Speed: `herdr-eng` starts about five times faster, and `--help` is grouped

- Why: every run built the parser of all 60+ commands, which imported about 240 modules. The managed Claude Code hooks run
  `herdr-eng` before and after each matched tool call, so each such call waited about one second.
- Only the invoked command's parser is built and imported now. Hooks take about 0.1 s instead of about 0.5 s each (measured
  on a 4-core Linux container). Commands, options and per-command help are unchanged; unknown commands and stray arguments are
  still reported against the whole command list.
- `herdr-eng --help` lists the commands under five headings, everyday ones first. Usage lines print `command` instead of
  repeating every command name.
