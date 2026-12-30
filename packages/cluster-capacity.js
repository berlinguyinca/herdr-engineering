import { escapeHtml as esc } from "./herdr-web-components/util.js";

function clusterRow(
  alias = "",
  cap = { cpus: 0, gpus: 0, memory_mib: 0, window: "night" },
  held = {},
) {
  const input = (label, name, max) =>
    `<label>${label}<input name="${name}" type="number" required min="0" max="${max}" step="1" value="${esc(String(cap[name]))}"></label>`;
  return `<fieldset data-cluster style="min-width:0;margin:12px 0">
    <legend>${esc(alias || "New cluster")}</legend>
    <div class="hd-grid">
      <label>Cluster alias<input name="alias" required maxlength="32" pattern="[a-z0-9][a-z0-9_\\-]*" value="${esc(alias)}" ${alias ? "readonly" : ""}></label>
      ${input("CPU limit", "cpus", 1000000)}
      ${input("GPU limit", "gpus", 100000)}
      ${input("Memory limit (MiB)", "memory_mib", 2147483647)}
      <label>Admission window<select name="window">
        <option value="night" ${cap.window === "night" ? "selected" : ""}>1–5 am Pacific</option>
        <option value="always" ${cap.window === "always" ? "selected" : ""}>All day</option>
      </select></label>
    </div>
    <p>Held at last refresh · ${esc(String(held.jobs ?? 0))} jobs · ${esc(String(held.cpus ?? 0))} CPUs · ${esc(String(held.gpus ?? 0))} GPUs · ${esc(String(held.memory_mib ?? 0))} MiB</p>
    <button type="button" class="hd-btn hd-btn--ghost" data-remove>Remove ${esc(alias || "draft")}</button>
  </fieldset>`;
}

function editor({ revision, policy, usage, audit }) {
  const rows = Object.entries(policy.clusters);
  const archived = Object.keys(usage).filter(
    (name) => !Object.hasOwn(policy.clusters, name),
  );
  return `<form data-capacity-form>
    <fieldset style="border:0;padding:0;min-width:0">
      <legend>Revision ${esc(String(revision))}</legend>
      <label>Global job limit<input type="number" min="0" step="1" max="100000" name="global_jobs" value="${esc(String(policy.global_jobs))}" required></label>
      <div data-rows>${rows.map(([name, cap]) => clusterRow(name, cap, usage[name])).join("")}</div>
      ${archived.map((name) => `<p>${esc(name)} is disabled with ${esc(String(usage[name].jobs))} outstanding holds.</p>`).join("")}
      <button class="hd-btn hd-btn--ghost" type="button" data-add>Add cluster</button>
      <label class="scheduler-confirm"><input type="checkbox" name="confirm" required> Confirm the new limits and any removals</label>
      <button class="hd-btn" type="submit">Save reservations</button>
    </fieldset>
  </form>
  ${
    audit?.length
      ? `<details><summary>Recent changes</summary>${audit
          .map(
            (change) =>
              `<details><summary>Revision ${esc(String(change.revision))} · ${esc(change.actor)} · ${esc(change.at)}</summary>
     <pre style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(JSON.stringify({ before: change.before, after: change.after }, null, 2))}</pre></details>`,
          )
          .join("")}</details>`
      : ""
  }`;
}

export function bindCapacity(panel, client) {
  const controller = new AbortController();
  const { signal } = controller;
  const status = panel.querySelector("[role=status]");
  const root = panel.querySelector("[data-editor]");
  const reload = panel.querySelector("[data-reload]");
  let revision = null,
    busy = false,
    stale = false;
  const load = async (body) => {
    if (busy || signal.aborted) return;
    busy = true;
    reload.disabled = true;
    const fieldset = root.querySelector("fieldset");
    if (fieldset) fieldset.disabled = true;
    status.textContent = body ? "Saving limits…" : "Reading limits…";
    try {
      const data = await client.schedulerCapacity(body, {
        signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
      });
      if (signal.aborted) return;
      const html = editor(data);
      revision = data.revision;
      stale = false;
      root.innerHTML = html;
      status.textContent = body
        ? `Saved revision ${revision}.`
        : "Limits loaded.";
    } catch (error) {
      if (signal.aborted) return;
      if (body) stale = true;
      status.textContent =
        error.status === 409
          ? "Limits changed elsewhere. Reload reservations to discard this draft and review the latest limits."
          : error.status === 403
            ? "An authorized operator is required."
            : body
              ? "Save could not be confirmed. Reload reservations before trying again."
              : "Capacity storage is unavailable.";
    } finally {
      busy = false;
      reload.disabled = false;
      if (fieldset) fieldset.disabled = stale;
    }
  };
  panel.addEventListener(
    "toggle",
    () => {
      if (panel.open && revision === null) void load();
    },
    { signal },
  );
  reload.addEventListener("click", () => void load(), { signal });
  root.addEventListener(
    "input",
    (event) => {
      if (event.target.name !== "confirm")
        root.querySelector("[name=confirm]").checked = false;
    },
    { signal },
  );
  root.addEventListener(
    "click",
    (event) => {
      if (busy || stale) return;
      const rows = root.querySelector("[data-rows]");
      if (event.target.closest("[data-add]")) {
        if (rows.children.length >= 16) {
          status.textContent = "At most 16 cluster aliases are supported.";
          return;
        }
        rows.insertAdjacentHTML("beforeend", clusterRow());
        rows.lastElementChild.querySelector("input").focus();
      } else if (event.target.closest("[data-remove]")) {
        event.target.closest("[data-cluster]").remove();
      } else return;
      root.querySelector("[name=confirm]").checked = false;
    },
    { signal },
  );
  root.addEventListener(
    "submit",
    (event) => {
      event.preventDefault();
      const form = event.target;
      if (stale || busy || !form.elements.confirm.checked || revision === null)
        return;
      const clusters = Object.create(null);
      for (const row of form.querySelectorAll("[data-cluster]")) {
        const fields = row.elements,
          name = fields.alias.value;
        if (Object.hasOwn(clusters, name)) {
          status.textContent = "Use a different alias for each cluster.";
          return;
        }
        clusters[name] = {
          cpus: fields.cpus.valueAsNumber,
          gpus: fields.gpus.valueAsNumber,
          memory_mib: fields.memory_mib.valueAsNumber,
          window: fields.window.value,
        };
      }
      void load({
        policy: {
          global_jobs: form.elements.global_jobs.valueAsNumber,
          clusters,
        },
        confirmed: true,
        expected_revision: revision,
      });
    },
    { signal },
  );
  return () => controller.abort();
}
