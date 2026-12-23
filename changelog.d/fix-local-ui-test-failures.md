### Fix: Personal assistant New thread is reliable during a slow load

Pressing New thread, or the `n` shortcut, while the thread list was still loading did nothing: the handler
was bound after awaits it did not depend on, so the button looked ready and ignored the keypress. It is
bound before them now.

Four further defects in the same handler were found by review and fixed:

- a repeat press started a second conversation. Every creation now goes through one in-flight request per
  assistant, so a second press joins the request already running.
- a create that landed after switching assistant left the previous assistant's thread selected under the
  new one, and the message load then requested it. The selection is only taken when that assistant is still
  the one on screen.
- a failed create was silent. A rejected request became an unhandled promise rejection; it now reports in
  the status line, to the element that is on screen when the failure lands.
- the handler redrew the view for an assistant the user had already left, discarding unsaved Configure
  edits there. It returns early instead.

### Fix: long identifiers scroll their table instead of the page

Cells holding a long id, hash or unbroken name now keep their width, so the table's own wrapper scrolls
rather than the whole page. Prose cells opt out with `data-wrap` and still wrap: the deployments problem
detail, the CI failure detail, both drill-down timelines, the scheduler explanation, the access history
reason, the access revoke confirmation and the access "Why trusted" column.

### Test: artifact report permalinks are pinned to the server's origin

The report view's Playwright test now requires a link that resolves against the server's own origin.
Before it, the check only rejected unexpected hrefs, which passes when there are no links at all.
Test only: artifacts-view.js already rewrote permalinks to full URLs.
