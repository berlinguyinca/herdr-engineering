### Fix: the local test suite runs green without extra setup

- Why: `npm test` could not complete on a clean checkout. Three separate causes: the handoff
  autopilot test resolved Python from `PATH` and ignored the checkout's own `.venv`, so it failed
  wherever `herdr-eng` was not installed; the report-reader test asserted a heading locator and a
  link count that predates the report permalinks; and the assistant keyboard test pressed `n` while
  the new-thread control was still being drawn.
- What users and agents see now: `npm test` needs no exported environment variable on a checkout
  that has a `.venv`. Tables inside a scroll wrapper keep their width and the wrapper scrolls
  instead of the page, on phones as narrow as 320px; tables without a wrapper still wrap their text,
  so nothing pushes the page sideways. The freshness chip stays beside the page title at 320px
  instead of widening the page.

### Fix: the CSS tokens the narrow-table rules referenced did not exist

- Why: `--status-passed` and `--warn` were referenced but never defined, so the task-drift and
  session-workspace views rendered those states with no colour at all.
- What users and agents see now: those states read as passed and warned, using the tokens the design
  system actually defines (`--status-ok`, `--warn-text`).