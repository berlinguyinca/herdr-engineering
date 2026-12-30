import { escapeHtml as esc } from "./herdr-web-components/util.js";

const STATUS = {
  fresh: "Read just now",
  stale: "Last read failed. Showing the previous answer",
  unavailable: "Cannot be read. Free capacity is unknown",
  not_configured: "Not configured for reading. Free capacity is unknown",
};
const amount = (row) =>
  `${esc(String(row.cpus))} CPUs · ${esc(String(row.gpus))} GPUs · ${esc(String(row.memory_mib))} MiB`;

function observed({ free, nodes, gpus_unconfirmed, skipped_rows, partitions }) {
  return `<p><strong>Free now</strong> · ${amount(free)} on ${esc(String(nodes.usable))} of ${esc(String(nodes.total))} nodes</p>
    ${nodes.planned ? `<p>${esc(String(nodes.planned))} of these nodes are planned for queued jobs, so their free CPUs may be taken soon.</p>` : ""}
    ${gpus_unconfirmed ? `<p>${esc(String(gpus_unconfirmed))} more GPUs are on busy nodes. Slurm does not report whether they are free.</p>` : ""}
    ${skipped_rows ? `<p>${esc(String(skipped_rows))} unreadable rows were left out, so more may be free.</p>` : ""}
    <details><summary>Partitions</summary>
      <p>A node can belong to several partitions, so these do not add up to the cluster.</p>
      <ul>${partitions.map((part) => `<li>${esc(part.name)} · ${!part.up ? "closed" : part.free ? amount(part.free) : "unknown"}</li>`).join("")}</ul>
    </details>`;
}

function reserved(row, stored, unreserved) {
  if (!stored) return "<p>Reservation limits are unavailable.</p>";
  if (!row)
    return `<p>No reservation. The planner cannot use this cluster.</p>
    ${unreserved ? `<p>Still held · ${esc(String(unreserved.jobs))} jobs · ${amount(unreserved)}</p>` : ""}`;
  return `<p><strong>Reservation</strong> · ${row.window === "night" ? "1–5 am Pacific" : "all day"}, ${row.open ? "open" : "closed"} now</p>
    <p>Limit · ${amount(row.limits)}</p>
    <p>Held · ${esc(String(row.held.jobs))} jobs · ${amount(row.held)}</p>
    <p>Remaining · ${amount(row.remaining)}</p>`;
}

export function renderCapacityReport({ clusters, reservations, global_jobs }) {
  const stored = reservations === "available";
  return `${stored ? `<p>${esc(String(global_jobs.held))} of ${esc(String(global_jobs.limit))} jobs held across all clusters.</p>` : ""}
    ${
      clusters
        .map(
          (
            row,
          ) => `<section data-cluster-report="${esc(row.alias)}" style="min-width:0;margin:12px 0;overflow-wrap:anywhere">
      <h3>${esc(row.label)}</h3>
      <p>${STATUS[row.status] ?? "Free capacity is unknown"}${row.observed_at && row.status !== "fresh" ? ` · last answer ${esc(row.observed_at)}` : ""}</p>
      ${row.observation ? observed(row.observation) : ""}
      ${reserved(row.reservation, stored, row.unreserved_holds)}
    </section>`,
        )
        .join("") || "<p>No cluster is configured or reserved.</p>"
    }`;
}

export function bindCapacityReport(panel, client) {
  const controller = new AbortController();
  const { signal } = controller;
  const root = panel.querySelector("[data-report]");
  const status = panel.querySelector("[data-report-status]");
  const button = panel.querySelector("[data-report-refresh]");
  let loaded = false;
  const load = async () => {
    if (button.disabled || signal.aborted) return;
    button.disabled = true;
    status.textContent = "Reading clusters…";
    try {
      const html = renderCapacityReport(
        await client.schedulerCapacityReport({
          signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
        }),
      );
      if (signal.aborted) return;
      root.innerHTML = html;
      loaded = true;
      status.textContent = "";
    } catch {
      if (signal.aborted) return;
      status.textContent = loaded
        ? "Refresh failed. The capacity shown is from the last refresh."
        : "Cluster capacity could not be loaded.";
    } finally {
      button.disabled = false;
    }
  };
  panel.addEventListener(
    "toggle",
    () => {
      if (panel.open && !loaded) void load();
    },
    { signal },
  );
  button.addEventListener("click", () => void load(), { signal });
  return () => controller.abort();
}
