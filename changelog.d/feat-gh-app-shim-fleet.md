### Add: every fleet host installs gh-app-shim as `gh`, and doctor reports hosts without it

- Why: the shim (#1100) was only ever installed by hand on one Mac. On bender, which runs the
  control plane, the always-on reviewer, fleet automerge and most agents, every `gh` call used the
  operator's personal 5000/h. Woodpecker shares that budget for commit statuses and config
  fetches, and it logged 200 rate-limit failures between 2026-12-09 and 2026-12-11.
- Now: `ansible/tasks/gh-app-shim.yml` runs in fleet sync and the daily fleet update, which only
  runs it with a pinned revision. It copies the shim from the pinned release already on the host and
  installs it at `~/.local/share/herdr-gh-app/gh-app-shim`, linked as `~/.local/bin/gh`, via the new
  `scripts/install-gh-app-shim.sh`. That script replaces an old hand-copied shim and never
  overwrites, or relinks, a real gh binary.
- The shim gains `HERDR_GH_APP_OVER_CALLER_TOKEN=on`. A service that sets `GH_TOKEN` for its own
  login (fleet automerge) can opt in so its allowlisted reads use the App. Its writes, and every
  other call, keep its token. `herdr-eng doctor` gains `gh_app_shim`,
  which warns when the first `gh` on PATH isn't the shim or the App key is missing or too open.
