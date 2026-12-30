import test from "node:test";
import assert from "node:assert/strict";
import { renderCapacityReport } from "./capacity-report.js";

const none = { cpus: 0, gpus: 0, memory_mib: 0 };
const row = (changes) => ({
  alias: "compute",
  label: "Compute",
  status: "fresh",
  observed_at: "2026-12-30T00:00:00+00:00",
  observation: {
    free: none,
    nodes: { usable: 0, planned: 0, total: 8 },
    gpus_unconfirmed: 0,
    skipped_rows: 0,
    partitions: [{ name: "low", up: true, usable_nodes: 0, free: none }],
  },
  reservation: null,
  ...changes,
});
const render = (clusters, reservations = "available") =>
  renderCapacityReport({
    clusters,
    reservations,
    global_jobs: reservations === "available" ? { limit: 4, held: 1 } : null,
  });

test("a full cluster shows zero and an unread cluster shows unknown", () => {
  assert.match(render([row()]), /Free now<\/strong> · 0 CPUs/);
  for (const status of ["unavailable", "not_configured"]) {
    const html = render([row({ status, observation: null })]);
    assert.match(html, /unknown/);
    assert.doesNotMatch(html, /0 CPUs/);
  }
});

test("an older answer carries its time", () => {
  assert.match(
    render([row({ status: "stale" })]),
    /previous answer · last answer 2026-12-30/,
  );
});

test("a reservation shows its window, limits, holds and remainder", () => {
  const reservation = {
    window: "night",
    open: false,
    limits: { cpus: 4, gpus: 1, memory_mib: 8 },
    held: { jobs: 1, cpus: 3, gpus: 0, memory_mib: 2 },
    remaining: { cpus: 1, gpus: 1, memory_mib: 6 },
  };
  const html = render([row({ reservation })]);
  assert.match(html, /1–5 am Pacific, closed now/);
  assert.match(html, /Remaining · 1 CPUs · 1 GPUs · 6 MiB/);
  assert.match(
    render([row()], "unavailable"),
    /Reservation limits are unavailable/,
  );
});

test("holds without a reservation are named", () => {
  const unreserved_holds = { jobs: 2, cpus: 3, gpus: 0, memory_mib: 2048 };
  const html = render([row({ unreserved_holds })]);
  assert.match(html, /No reservation/);
  assert.match(html, /Still held · 2 jobs · 3 CPUs · 0 GPUs · 2048 MiB/);
  assert.doesNotMatch(render([row()]), /Still held/);
});

test("doubtful capacity is named and labels are escaped", () => {
  const seen = row().observation;
  const html = render([
    row({
      label: "<img src=x>",
      observation: {
        ...seen,
        nodes: { usable: 4, planned: 4, total: 8 },
        gpus_unconfirmed: 3,
        skipped_rows: 2,
        partitions: [{ name: "gpu", up: true, usable_nodes: 0, free: null }],
      },
    }),
  ]);
  assert.match(html, /4 of these nodes are planned/);
  assert.match(html, /gpu · unknown/);
  assert.match(html, /3 more GPUs/);
  assert.match(html, /2 unreadable rows/);
  assert.doesNotMatch(html, /<img/);
});
