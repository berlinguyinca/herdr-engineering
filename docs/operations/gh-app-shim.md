# Agent `gh` on the herdr-engineering GitHub App

`scripts/gh-app-shim` is installed as `gh` ahead of the real binary
(`~/.local/share/herdr-gh-app/gh-app-shim`, linked from `~/.local/bin/gh`). Each call runs the real gh with an
installation token of the herdr-engineering App (id 5532935) for the repository's owner, so agent traffic uses the
App's per-installation rate limit (5000-12500/h each) instead of the owner's personal OAuth token. That token stays
for Woodpecker (webhooks, config fetch, statuses, clones), which stalls when it runs out.

- Owner: `-R/--repo`, `GH_REPO`, a `repos|orgs|users/<owner>` api path, a github.com URL, else the cwd's `origin`.
- Writes go through the App only when the installation holds contents, pull_requests and issues at write;
  otherwise they use the operator's login. Reads always use the App.
- Kept on the operator's login: `gh auth` (so git's credential helper and pushes are unchanged), `gh api user`,
  anything with `@me`, and calls where `GH_TOKEN`/`GITHUB_TOKEN` is already set.
- Fails open: no key, no installation or a GitHub error runs gh with the operator's login and logs one line to
  `~/.cache/herdr-gh-app/shim.log` (no secrets). `HERDR_GH_APP=off` bypasses it.
- Tokens are cached per owner in `~/.cache/herdr-gh-app/token-<owner>.json` (0600) until 5 min before expiry.

## The App key

`~/.config/herdr-engineering/github-app/github-app.pem` (dir 0700, file 0600) on bender (control plane), bigmac and
whiteale; the copies are checked by SHA-256. If every copy is lost, generate a new private key in the App's
settings on GitHub and put it at the same path on each host: nothing else needs to change.
