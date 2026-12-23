### Fix: tables no longer push the page sideways on narrow screens

- Why: a wrapped data table let a long cell (an unbroken id, a hash) widen the row until the whole page
  scrolled instead of the table's own wrapper. Separately, applying `white-space: nowrap` to every `.hd-table`
  cell overcorrected: `analytics-view.js` and `artifact-collaborators.js` render a table with no wrapper, and
  with no scroller to fall back to the row grew to its content — measured at 912px of scrollWidth in a 390px
  viewport. A stacked table was broken the same way below the 600px breakpoint, where each cell becomes its
  own labelled block and needs to wrap.
- What users and agents see now: a table inside a scroll wrapper keeps its columns and the wrapper scrolls;
  an unwrapped table's text wraps, so the page never scrolls sideways; and a stacked table still stacks into
  labelled blocks on a phone. The freshness chip stays beside the page title at 320px instead of widening the
  page. Verified in a real browser at 1100px, 768px and 390px against the shipped stylesheets.

### Fix: two CSS tokens that were referenced but never defined

- Why: `task-drift-view.js` used `var(--status-passed)`, which no theme defines and which was written without
  a fallback, so the "drift relevant" left border rendered with no colour at all.
  `session-workspace.css` used `var(--warn)`, also undefined; that one had an amber fallback, so the drift line
  was visible but not the colour the design system intends.
- What users and agents see now: both read from the tokens the design system actually defines — `--status-ok`
  for the passed/relevant border and `--warn-text` for the drift line — so they match the rest of the UI in
  light and dark.
The "New thread" button also becomes responsive at the right moment: its handler was attached after
the thread and message loads and the voice module import, none of which it needs, so the button was
visible and clickable-looking while pressing it did nothing. The `n` shortcut clicks that button, so
a slow load used to swallow the keypress. It is bound before the loads now, which is what the
assistant keyboard test was pressing into.
