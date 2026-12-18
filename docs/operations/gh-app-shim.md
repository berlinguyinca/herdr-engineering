# Agent `gh` on the herdr-engineering GitHub App

`scripts/gh-app-shim` is installed as `gh` ahead of the real binary
(`~/.local/share/herdr-gh-app/gh-app-shim`, linked from `~/.local/bin/gh`). For the agents' high-volume
calls (the allowlists below) it runs the real gh with an installation token of the herdr-engineering App (id
5532935) for the repository's owner, so that traffic uses the App's per-installation rate limit (5000-12500/h each)
instead of the owner's personal OAuth token. Every other call runs unchanged with the operator's login. That token stays
for Woodpecker (webhooks, config fetch, statuses, clones), which stalls when it runs out.

- Writes keep the operator's login by default: the poster of a comment, status or PR is visible, and
  checks such as `trusted_logins` in `.herdr/pipeline.yaml` trust only that login. `HERDR_GH_APP_WRITES=on` opts
  in to the write allowlist below.
- Owner: the last `-R/--repo`, a literal `repos|orgs|users/<owner>` api route, a github.com URL argument,
  `GH_REPO`, else the repository gh itself would use: the `gh repo set-default` choice (git config
  `remote.<name>.gh-resolved`), else `origin`. A remote or default on any host other than github.com gives no owner,
  so the call keeps the operator's login.
- Reads use the App only for an allowlist (`APP_READS`): `pr view/list/checks/diff`, `issue view/list`, `run`,
  `workflow`, `label` and `cache` reads (subcommand right after the group), `gh api` GETs of
  repository data under `repos/OWNER/REPO` (`_API_READ_ROUTES`). Raw `gh api graphql` keeps the operator's login. Other reads (`repo`, `search`, `browse`, ...) keep the operator's login.
- Writes use it only for an allowlist: `pr create/comment/edit/close/reopen/ready/merge/
  update-branch` and `issue create/comment/edit/close/reopen`, each with the subcommand right after the group and
  only the flags listed for it in `WRITE_COMMANDS`, plus the `gh api` writes listed in `_API_WRITES` (method and route: create/edit issues and PRs, comments, labels, merge, update-branch, commit statuses); and only when the installation holds the permission each needs at write. Every other write (an
  unlisted flag, grouped short flags, `pr review`, project flags) uses the operator's login, as before the shim.
- Kept on the operator's login: `gh auth` (so git's credential helper and pushes are unchanged), `gh api user`,
  anything with `@me`, and calls where `GH_TOKEN`/`GITHUB_TOKEN` is already set.
- Fails open while getting a token: no key, no installation, an installation limited to selected repositories,
  or a GitHub error when minting runs gh with the operator's login and logs one line to
  `~/.cache/herdr-gh-app/shim.log` (no secrets). Once gh runs with the App token, an error from GitHub (403, 404)
  is gh's answer as usual; nothing is retried. `HERDR_GH_APP=off` bypasses the shim.
- Tokens are cached per owner in `~/.cache/herdr-gh-app/token-<app id>-<owner>.json` (0600) until 5 min before expiry.

## Installation on every fleet host

Fleet sync (`ansible/playbooks/fleet-sync.yml`) and the daily fleet update (with a pinned revision)
run `ansible/tasks/gh-app-shim.yml`. It copies the shim from the selected release already on the
host and runs `scripts/install-gh-app-shim.sh`, which:
- installs the shim at `~/.local/share/herdr-gh-app/gh-app-shim` and links `~/.local/bin/gh` to it;
- replaces an older hand copy of the shim;
- leaves a real gh binary, or a link to one, alone and prints `kept:`.

By hand, from a checkout: `scripts/install-gh-app-shim.sh scripts/gh-app-shim`.

`herdr-eng doctor` reports `gh_app_shim`. It warns when the first `gh` on PATH is not the shim or
the App key is missing or not 0600. A host whose agents and services use `/usr/bin/gh` directly
spends the operator's personal 5000/h, which Woodpecker shares for commit statuses and config
fetches.

A service that sets `GH_TOKEN` for its own login bypasses the App, unless it sets
`HERDR_GH_APP_OVER_CALLER_TOKEN=on`. Then its allowlisted reads use the App, and its writes and
every other call keep its token.

## The App key

`~/.config/herdr-engineering/github-app/github-app.pem` (dir 0700, file 0600) on bender (control plane), bigmac and
whiteale; the copies are checked by SHA-256. If every copy is lost, generate a new private key in the App's
settings on GitHub and put it at the same path on each host: nothing else needs to change.
