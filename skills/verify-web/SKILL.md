---
name: verify-web
description: Actually look at a website or web UI before saying it works - crawl every page and nav link, catch 404/500s, console errors and failed API calls, take desktop and phone screenshots, open and inspect them, compare side-by-side with a reference site or screenshot, and drive the main user flows in a real browser. Use after building, changing or deploying any website, dashboard, web UI, frontend page or HTML artifact, whenever the owner pastes a screenshot or a browser diagnostics/console block, and before any report that says a page "works", "is live" or "matches". Triggers on "website", "webpage", "UI", "frontend", "dashboard", "look and feel", "like the inspiration", "BinView", "page doesn't work".
---

# Verify a website by looking at it

`curl -s URL | head` is not verification. It proves the server returned bytes. It says
nothing about whether the nav links work, the JavaScript runs, the API calls succeed, or
the page looks like what was asked for. Across the fleet, 504 sessions built web UI and only
31% ever opened a browser. The owner's correction is nearly always the same: "have you
looked at the webpage? half the pages don't work".

## 1. Crawl it (mechanical defects)

```bash
SK=$(ls -d ~/.claude/skills/verify-web ~/.codex/skills/verify-web ~/.pi/agent/skills/verify-web ~/.config/opencode/skills/verify-web 2>/dev/null | head -1)
python3 "$SK/scripts/crawl.py" https://the-site/ .verify/web \
    --reference https://the-reference-site/ \
    --routes /compare /batch /docs
```

`--reference` is only for when the spec names a reference site. `--routes` lists every page the
spec requires; those are always visited, even past `--max-pages`. Pages discovered but left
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

Use the deployed URL for deployed work. For local work, start the real server
with its real backend (not a mock) and crawl `http://127.0.0.1:<port>/`.

## 2. Drive the golden paths (functional defects)

Every page with a form or button that does something gets an interaction test. Write it as
a Playwright test in the repo (`tests/e2e/*.spec.ts` with `npx playwright test`, or
`pytest-playwright`) so CI keeps running it:

- fill the form with a realistic input (for a scientific tool, the known-answer fixture
  from `verify-functional`), submit, and wait for the result
- assert on the **content** of the result, not just that an element exists: e.g. "the removed-peaks
  table lists m/z 100.1234", "the plot has 5 points, 1 red"
- exercise upload, download, pagination, error states (bad input shows a message, not a stack trace)
- check every endpoint the page calls returns 2xx. A page that renders while its data calls
  404 is broken (the BinView "diagnostics" failure the owner pasted dozens of times).

## 3. Look at the screenshots yourself

Open the PNGs with your image-reading tool, at least index plus every page in the
spec, desktop and phone. For each one, write one line: what is on screen, and what is wrong.
If your model cannot read images, hand the PNG paths to a vision-capable reviewer
(pi vision route, or `claude -p --model sonnet` with the files) and quote its answer.

When a reference exists, compare each pair (`site/X.desktop.png` against `reference/X.desktop.png`)
and list the differences: palette, typography, header and branding, layout grid, components
(drop zone vs textarea, segmented controls vs selects), result visualisation, footer.
"Matches the reference" requires that list to be empty or each item to be accepted by the owner.
Reuse the reference's CSS and components rather than writing a new theme. Also check
`routes_in_reference_missing_here` in `report.json`.

## 4. Record the evidence

Keep `.verify/web/report.json` and the screenshots (gitignored) and cite them in the
final report:

| Page | Status | Console errors | Failed calls | Looks like reference? | Evidence |
|---|---|---|---|---|---|

Report a page as working only when its row is clean **and** you looked at its screenshot.
