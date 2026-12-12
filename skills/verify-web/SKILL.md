---
name: verify-web
description: Actually look at a website or web UI before saying it works - capture every required page at phone, tablet and desktop with Screenwright (the standard tool for every screen/UI review), open and inspect the screenshots, compare side-by-side with a reference site or the previous version, crawl every page and nav link for 404/500s, console errors and failed API calls, and drive the main user flows in a real browser. Use after building, changing or deploying any website, dashboard, web UI, frontend page or HTML artifact, for responsive/viewport checks, before/after reviews, iOS simulator or native macOS UI checks, whenever the owner pastes a screenshot or a browser diagnostics/console block, and before any report that says a page "works", "is live" or "matches". Triggers on "website", "webpage", "UI", "frontend", "dashboard", "screenshot", "look and feel", "like the inspiration", "BinView", "page doesn't work".
---

# Verify a website by looking at it

`curl -s URL | head` is not verification. It proves the server returned bytes. It says
nothing about whether the nav links work, the JavaScript runs, the API calls succeed, or
the page looks like what was asked for. Across the fleet, 504 sessions built web UI and only
31% ever opened a browser. The owner's correction is nearly always the same: "have you
looked at the webpage? half the pages don't work".

**Screenwright is the standard tool for every screen/UI review**: screenshots, visual checks after a
change, before/after, responsive viewports, iOS/iPad simulator and native macOS. Use its `sw` CLI
(details: the `screenwright-review` skill). Do not hand-roll Playwright screenshot scripts.
`crawl.py` (step 2) stays only for what Screenwright does not do: link discovery, per-page HTTP
status and failed sub-requests. It takes no screenshots.

## 0. Get Screenwright

```bash
SK=$(ls -d ~/.claude/skills/verify-web ~/.codex/skills/verify-web ~/.pi/agent/skills/verify-web ~/.config/opencode/skills/verify-web 2>/dev/null | head -1)
SW=~/.agents/skills/screenwright-review/scripts/sw
# $SK is a symlink into the herdr-engineering checkout, so $SK/../.. is that checkout
[ -x "$SW" ] || bash "$SK/../../scripts/install-screenwright.sh"   # missing: install it, never skip the check
"$SW" doctor
```

`sw doctor` lists each adapter as `ready` or with the exact prerequisite missing. If `sw` prints that
the checkout or its dependencies are missing, run `scripts/install-screenwright.sh` (above) again
and rerun; do not run the CLI some other way. The macOS adapter needs its helper built (the
installer does it; else the `swift build` line `sw doctor` prints) and Accessibility + Screen
Recording permission for the terminal, which only the owner can grant.

| Platform | State |
|---|---|
| Web (Playwright, Chromium) | verified |
| iPhone / iPad simulator (XCUITest) | verified |
| Native macOS (AX + window capture) | verified; needs the permissions above |
| watchOS | not verified |
| Android | not available (no SDK/AVD/APK); `sw` exits 3 |
| Linux Qt/GTK | reserved contract only; `sw` exits 3 |

Exit codes: 0 ok, 1 failed, 2 usage, 3 `blocked` (a prerequisite is missing; the message names it),
4 `not_verified` (ran but proved nothing, e.g. capture only or zero tests), 5 policy, 70 internal.
3 and 4 are never a pass. Report them as such, with the prerequisite, and fix what you can.

## 1. Capture every page (Screenwright)

Describe the pages in two small files kept in the repo (they are also the regression check):

```yaml
# site.app.yaml
schema_version: "1"
app: { id: my-site, repository: "<org/repo>", platforms: [web] }
design: { profile: screenwright-default, version: "0.1.0" }
test:
  base_url: https://the-site/           # deployed URL, or http://127.0.0.1:<port> for local work
  scenarios: [site.scenario.yaml]
permissions:
  allow_origins: [https://the-site]     # navigation outside these origins is refused (exit 5)
```

```yaml
# site.scenario.yaml - one launch + assert + capture per page the spec or ACCEPTANCE.md names
scenario: site-pages
app_id: my-site
mode: test-fixtures-only
steps:
  - launch: /
  - assert_visible: "role:heading:Compare spectra"   # testid:<id> | role:<role>:<name>; no CSS
  - capture: home
  - launch: /compare
  - assert_visible: testid:compare-form
  - capture: compare
```

```bash
"$SW" test --app site.app.yaml --viewport mobile,tablet,desktop   # PASSED <scenario> <run-id> + run dir
"$SW" verify --run .screenwright/runs/<run-id> --strict             # OK: N artifacts verified
```

The run directory (`.screenwright/runs/<run-id>/`, keep it gitignored) is the evidence bundle:
`run.json` (status, steps, environment, sha256 of every artifact), `run.json.sha256`,
`screenshots/<viewport>-<capture>.png`, `semantic/*.aria.yml` and `traces/`. A failed step still
writes `screenshots/<viewport>-failure-step-<n>.png` and its ARIA tree: open them, they show what
the page really rendered. `run.json` `observations` lists console and page errors; each one is a
defect even when the run passed.

Use the deployed URL for deployed work. For local work, start the real server with its real
backend (not a mock); `test.serve` in the app manifest can start it (see Screenwright's
`examples/web-fixture.app.yaml`).

No scenario yet and many pages? `"$SW" review init <url> --dry-run` discovers the pages (sitemap
and a same-origin crawl) and shows the plan; without `--dry-run` it writes a `screenwright.review.json`
that captures every page at phone, tablet and desktop, light and dark, for `sw review capture` and
`sw review auto` (see the `screenwright-review` skill; only run configs you generated or read). For Angular, Next.js or React repos, `"$SW" web before-after --project
<app> --before <ref> --after <ref>` builds and captures two git refs. Those captures are
`not_verified` (capture only, no assertions): they show the screens but prove no behaviour.

## 2. Crawl it (mechanical defects Screenwright does not check)

```bash
python3 "$SK/scripts/crawl.py" https://the-site/ .verify/web \
    --reference https://the-reference-site/ \
    --routes /compare /batch /docs
```

It visits every page at a desktop and a phone viewport and records HTTP status, console errors,
failed sub-requests, redirects and near-empty pages. `--reference` also lists the reference's
routes missing here (`routes_in_reference_missing_here` in `report.json`). `--routes` lists every page
the spec requires; those are always visited, even past `--max-pages`. Pages discovered but left
unvisited because of the cap are listed in the output and in `report.json`.

Pass `--routes` with every page the spec or `ACCEPTANCE.md` names. The crawler only follows `<a href>`.
That misses SPA routes, and it misses pages whose nav link someone deleted. Deleting a link to a
broken page does not fix the page. If the spec requires it, it must load.

- Exit 0: every reachable page is 2xx, with no console errors, no failed sub-requests, no empty page, and no discovered link that redirects to a different path or another origin (a login page counts; a trailing-slash redirect and a redirect of the start page do not). Hash routes are checked only when you pass them with `--routes`.
- Exit 2: defects are listed. Fix every one, redeploy, and crawl again.
- Exit 3: Playwright or Chromium is missing. **Install it** (`python3 -m pip install playwright &&
  python3 -m playwright install chromium`, in a venv if needed) and rerun. Never treat a missing
  browser as a pass. `herdr-eng browser` currently returns `ok:false "safe fallback"` on hosts
  without Playwright. That is a failure, not evidence.

## 3. Drive the golden paths (functional defects)

Every page with a form or button that does something gets an interaction test. Simple flows
fit the scenario DSL (`tap`, `type: {target, text}`, `assert_text: {target, text}`, `wait_for`,
`capture`) and run in the same `sw test`. Anything more (uploads, downloads, API checks) is a
Playwright test in the repo (`tests/e2e/*.spec.ts` with `npx playwright test`, or
`pytest-playwright`) so CI keeps running it:

- fill the form with a realistic input (for a scientific tool, the known-answer fixture
  from `verify-functional`), submit, and wait for the result
- assert on the **content** of the result, not just that an element exists: e.g. "the removed-peaks
  table lists m/z 100.1234", "the plot has 5 points, 1 red"
- exercise upload, download, pagination, error states (bad input shows a message, not a stack trace)
- check every endpoint the page calls returns 2xx. A page that renders while its data calls
  404 is broken (the BinView "diagnostics" failure the owner pasted dozens of times).

## 4. Look at the screenshots yourself

Open the PNGs in `screenshots/` with your image-reading tool: at least the index plus every page in
the spec, phone and desktop. For each one, write one line: what is on screen, and what is wrong.
If your model cannot read images, hand the PNG paths to a vision-capable reviewer (pi vision
route, or `claude -p --model sonnet` with the files) and quote its answer. A gallery of a run:
`"$SW" report --run .screenwright/runs/<run-id>` (writes `gallery.html` in the run).

**Against a reference or the previous version**, capture both sides with the same scenario and
viewports (a second app manifest whose `base_url` is the reference site or the old deployment),
then compare. Screens pair by capture name, device, orientation and appearance, never by file name:

```bash
"$SW" review --before <reference-run-id> --after <site-run-id>      # per screen: changed / unchanged / unpaired
"$SW" review open --mode compare --before <reference-run-id> --after <site-run-id> --json
```

`review open` starts (or reuses) the live review page and prints its `url`. The URL carries a
`?key=` that grants access: give it to the owner, never paste it into issues or logs. When the
owner should approve screens, `"$SW" review wait --before <id> --after <id>` blocks until they press
Finish (exit 3 is a timeout: ask, then wait again); its `needs_change` tasks are your work list.
`"$SW" review stop` ends the server. The full before/after loop, iOS/iPad and macOS captures and
`sw review capture` from a `screenwright.review.json` are in the `screenwright-review` skill.

List the differences for each pair: palette, typography, header and branding, layout grid, components
(drop zone vs textarea, segmented controls vs selects), result visualisation, footer.
"Matches the reference" requires that list to be empty or each item to be accepted by the owner.
"unchanged" from `sw review` is a pixel-hash signal, not your verdict: you still look. Reuse the
reference's CSS and components rather than writing a new theme.

## 5. Record the evidence

Cite the Screenwright run (`.screenwright/runs/<run-id>/run.json`, its status and the `sw verify`
result), the screenshots you opened, and `.verify/web/report.json`, in the final report:

| Page | Status | Console errors | Failed calls | Looks like reference? | Evidence |
|---|---|---|---|---|---|

Report a page as working only when its row is clean **and** you looked at its screenshot.
Say `verified` only for a run Screenwright executed and sealed as `passed`; imported or capture-only
runs are `not_verified`, and you say so in the same sentence.
