import test from "node:test";
import assert from "node:assert/strict";
import { overviewCards, sanitizeOverviewPreferences } from "./overview-view.js";
import { usageStrip } from "./analytics-view.js";
import { sessionEntries } from "./sessions-view.js";

test("old layout settings cannot restore removed counters", () => {
  for (const enabled of [false,true]) {
    const known = overviewCards(enabled);
    assert.ok(!known.includes("obsolete"));
    assert.ok(!sanitizeOverviewPreferences({order:["obsolete"]}).order.includes("obsolete"));
  }
  assert.doesNotMatch(usageStrip({unknown:{total:7,completion_rate:88}}), /88%/);
});
test("workspace labels require reported identity", () => {
  const [row] = sessionEntries([{session_id:"s",workspace_id:"w1",workspace_name:"Desktop"}]);
  assert.equal(row.workspace,"Desktop");
});

import { renderVersionRow } from "./artifact-history.js";
import { deliveryQuery } from "./sessions-view.js";

test("native revision counters never become Git links", () => {
  assert.equal(deliveryQuery({ revision: "42" }, "session").toString(), "");
  const sha = "a".repeat(40);
  const params = deliveryQuery(
    { repository_id: "github.com/org/repo", commit_sha: sha, revision: "42" },
    "session",
  );
  assert.equal(params.get("repository"), "org/repo");
  assert.equal(params.get("search"), sha);
});
test("versions link recorded provenance using the recorded session", () => {
  const html = renderVersionRow({
    version_id: "v1",
    session_id: "a/b",
    job_id: "<job>",
    origin_project_id: "proj",
    commit_sha: "a".repeat(40),
  });
  assert.match(html, /herd\/session\/a%2Fb/);
  assert.match(html, /&lt;job&gt;/);
  assert.match(html, /proj/);
  assert.match(html, /aaaaaaa/);

});

import { compactSessionRow } from "./sessions-view.js";
test("workspace labels retain direct session and usage links", () => {
  const [entry] = sessionEntries([{session_id:"s", workspace_id:"w2"}]);
  const html=compactSessionRow(entry);
  assert.match(html,/Workspace: w2/);
  assert.ok(html.includes("#/herd/session/s"));
  assert.ok(html.includes("#/llm/session/s"));
});
