# Screenwright (tracked upstream)

Screenwright is the standard tool for every screen/UI review in herdr-engineering: screenshots, visual
checks after a web/UI change, before/after reviews, viewport checks, iOS/iPad simulator and native macOS UI.
`skills/verify-web` and the managed defaults (the verification block and the SessionStart reminder) send that
work to the `screenwright-review` skill and its `sw` CLI. Android is not available and Linux Qt/GTK is a
reserved contract; `sw` exits 3 (`blocked`) for them.

`scripts/install.sh` step 7d runs `scripts/install-screenwright.sh`, which keeps
[berlinguyinca/screenwright](https://github.com/berlinguyinca/screenwright) at the latest `origin/main`.
It is the one upstream in `lock/upstreams.yaml` that is deliberately not pinned.

```sh
scripts/install.sh                         # includes it
scripts/install-screenwright.sh            # just this step
scripts/install.sh --no-screenwright       # opt out (or HERDR_INSTALL_SCREENWRIGHT=0)
```

| Run | Result |
|---|---|
| first | clone to `~/.local/share/herdr-engineering/screenwright` |
| later | `git fetch`, fast-forward to `origin/main` |
| dirty checkout, other branch, or diverged main | left untouched, message on stderr, exit 0 |
| clone/fetch fails | non-zero exit; `install.sh` warns and continues |

- After a move of HEAD (or when `node_modules/.bin/tsx` is missing) it runs `npm ci` in the checkout (`npm install` only
  without a lockfile), which `skills/screenwright-review/scripts/sw` needs; a failure only warns. `npm install` would rewrite
  `package-lock.json`, and the next run would then skip the dirty checkout.
- On macOS with `swift`, after a move of HEAD (or when the binary is missing) it builds the macOS adapter's helper
  (`swift build -c release --package-path adapters/macos/helper`); without it `sw doctor` reports the macOS adapter blocked.
  A failure only warns. Accessibility and Screen Recording permission for the terminal are still granted by hand.
- It then runs the checkout's `skills/screenwright-review/scripts/ensure-install.sh`, which symlinks the skill into
  `~/.agents/skills` and the four harness skill dirs and never overwrites a real file (a conflict only warns).
  `sw` finds the checkout through that symlink, or `$SCREENWRIGHT_HOME`.
- The last stdout line is `screenwright=<short sha> changed=<true|false>`; the resolved sha is recorded only there.
- Env: `HERDR_SCREENWRIGHT_URL` (default `git@github.com:berlinguyinca/screenwright.git`, fetched with ssh `BatchMode`),
  `HERDR_SCREENWRIGHT_DIR`, `HERDR_SCREENWRIGHT_REF` (pin a tag or sha, detached, instead of tracking main),
  `HERDR_SCREENWRIGHT_NPM=0` (skip npm), `HERDR_SCREENWRIGHT_SWIFT=0` (skip the macOS helper build).
