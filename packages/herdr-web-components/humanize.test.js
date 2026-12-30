// Unit tests for humanize.js (pure, node-testable).
// Run with:  node --test humanize.test.js
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  describeEvent,
  sessionSummary,
} from "./humanize.js";


test("host registered reads as a human sentence with tailnet ip", () => {
  const d = describeEvent({
    event_type: "HostRegistered",
    entity_id: "bender",
    payload: { host_name: "bender", tailnet_ip: "100.64.8.6" },
  });
  assert.equal(d.title, "Host online");
  assert.match(d.detail, /bender joined the fabric \(100\.64\.8\.6\)/);
  assert.equal(d.muted, undefined);
});

test("host heartbeat is muted (low signal)", () => {
  const d = describeEvent({
    event_type: "HostHeartbeat",
    payload: { host_name: "bender" },
  });
  assert.equal(d.muted, true);
});

test("session started names the agent, workspace and host", () => {
  const d = describeEvent({
    event_type: "SessionStarted",
    payload: { agent_role: "pi", workspace_name: "herdr frontend work", host_id: "bender" },
  });
  assert.equal(d.title, "pi started");
  assert.match(d.detail, /pi began working in “herdr frontend work” on bender/);
});

test("session updated reports the status with the workspace title", () => {
  const d = describeEvent({
    event_type: "SessionUpdated",
    payload: { agent_role: "pi", status: "blocked", workspace_name: "herdr frontend work" },
  });
  assert.equal(d.title, "pi → blocked");
  assert.match(d.detail, /pi is blocked in “herdr frontend work”/);
});

test("session terminated says stopped", () => {
  const d = describeEvent({
    event_type: "SessionTerminated",
    payload: { agent_role: "pi", workspace_name: "wcmc - release" },
  });
  assert.equal(d.title, "pi stopped");
  assert.match(d.detail, /wcmc - release/);
});

test("agent role falls back to 'agent' when absent", () => {
  const d = describeEvent({
    event_type: "SessionStarted",
    payload: { workspace_name: "herdr frontend work" },
  });
  assert.equal(d.title, "agent started");
});

test("unknown event falls back to a compact payload summary, no raw json", () => {
  const d = describeEvent({
    event_type: "MysteryThing",
    payload: { alpha: "1", beta: null, nested: { x: 2 } },
  });
  assert.equal(d.title, "MysteryThing");
  assert.ok(!/{"alpha"/.test(d.detail));
  assert.match(d.detail, /alpha: 1/);
  assert.ok(!/nested/.test(d.detail)); // object values skipped
});

test("sessionSummary hides zero message/tool counts (uninformative)", () => {
  const s = { agent_role: "pi", model: "gpt5", workspace_name: "herdr frontend work",
    host_id: "bender", messages: 0, tool_calls: 0 };
  const summary = sessionSummary(s);
  assert.match(summary, /pi · gpt5 · in “herdr frontend work” on bender/);
  assert.ok(!/0 msg/.test(summary));
  assert.ok(!/tool calls/.test(summary));
});

test("sessionSummary includes message counts only when non-zero", () => {
  const s = { agent_role: "pi", messages: 12, tool_calls: 4 };
  const summary = sessionSummary(s);
  assert.match(summary, /12 msg \/ 4 tool calls/);
});

test("sessionSummary shows what a session is doing (summary) and its branch", () => {
  const s = { agent_role: "pi", summary: "go-modules refresh failure",
    branch: "master_ai@d9891173", workspace_id: "wH", host_id: "bender" };
  const summary = sessionSummary(s);
  assert.match(summary, /— go-modules refresh failure/);
  assert.match(summary, /\[master_ai@d9891173\]/);
});

test("sessionSummary omits summary/branch when absent", () => {
  const s = { agent_role: "pi", workspace_name: "herdr frontend work" };
  const summary = sessionSummary(s);
  assert.ok(!/— /.test(summary));
  assert.ok(!/\[/.test(summary));
  assert.match(summary, /pi · in “herdr frontend work”/);
});
