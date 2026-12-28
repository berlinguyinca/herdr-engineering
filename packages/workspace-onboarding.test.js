import test from "node:test";
import assert from "node:assert/strict";
import { overviewCards, sanitizeOverviewPreferences } from "./overview-view.js";
import { usageStrip } from "./analytics-view.js";
import { sessionEntries } from "./sessions-view.js";

test("old layout settings cannot restore mission counters", () => {
  for (const enabled of [false, true]) {
    assert.ok(!overviewCards(enabled).includes("missions"));
    assert.ok(
      !sanitizeOverviewPreferences({ order: ["missions"] }).order.includes(
        "missions",
      ),
    );
  }
  assert.doesNotMatch(
    usageStrip({ missions: { total: 7, completion_rate: 88 } }),
    /mission|88%/i,
  );
});
test("workspace association is distinct from historical Pi records", () => {
  const session = { session_id: "s", mission_key: "herdr-ws:w1" };
  const [row] = sessionEntries(
    [session],
    [{ mission_id: "herdr-ws:w1", title: "Desktop" }],
  );
  assert.equal(row.workspace, "Desktop");
  assert.equal(row.mission, null);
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
test("versions link recorded provenance without inventing a mission", () => {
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
  assert.doesNotMatch(html, /mission/i);
});

import { compactSessionRow } from "./sessions-view.js";
test("workspace does not obscure a verified historical link", () => {
  const [entry] = sessionEntries(
    [{ session_id: "s", workspace_id: "w2", mission_key: "pi:old" }],
    [{ mission_key: "pi:old", title: "Earlier work" }],
  );
  const html = compactSessionRow(entry);
  assert.match(html, /Workspace: w2/);
  assert.match(html, /Earlier work/);
});
