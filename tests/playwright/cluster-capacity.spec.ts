import { test, expect } from "playwright/test";

test("an operator can pause reservations without overwriting a stale draft", async ({
  page,
  context,
}) => {
  const key = process.env.CAPACITY_TEST_CREDENTIAL;
  if (!key || !process.env.CAPACITY_TEST_URL?.startsWith("http://127.0.0.1:"))
    throw new Error("Run from test_cluster_reservations.py");
  await context.setExtraHTTPHeaders({ "X-API-Key": key });
  await page.setViewportSize({ width: 390, height: 840 });
  await page.goto("/#/scheduling");
  const panel = page.locator("[data-cluster-capacity]");
  await panel.locator("summary").click({ timeout: 6000 });
  await panel.getByRole("button", { name: "Add cluster" }).click();
  await panel.getByLabel("Cluster alias").fill("compute");
  await panel.getByLabel("Global job limit").fill("4");
  await panel.getByLabel("CPU limit").fill("3");
  await panel.getByLabel("Memory limit (MiB)").fill("1024");
  const save = panel.getByRole("button", { name: "Save reservations" });
  await panel.getByRole("checkbox").check();
  await save.click();
  await expect(panel.getByRole("status")).toContainText("Saved revision 1");
  await expect(
    panel.getByText("Revision 1", { exact: false }).last(),
  ).toBeVisible();
  const other = await context.newPage();
  await other.goto("/#/scheduling");
  const second = other.locator("[data-cluster-capacity]");
  await second.locator("summary").click();
  await second.getByLabel("CPU limit").fill("0");
  await second.getByRole("checkbox").check();
  await second.getByRole("button", { name: "Save reservations" }).click();
  await expect(second.getByRole("status")).toContainText("Saved revision 2");
  await panel.getByLabel("CPU limit").fill("2");
  await panel.getByRole("checkbox").check();
  await save.click();
  await expect(panel.getByRole("status")).toContainText("changed");
  await expect(panel.getByLabel("CPU limit")).toHaveValue("2");
  await panel.getByRole("button", { name: "Reload reservations" }).click();
  await expect(panel.getByLabel("CPU limit")).toHaveValue("0");
  expect(
    await panel.evaluate((e) => e.scrollWidth - e.clientWidth),
  ).toBeLessThanOrEqual(1);
});

test("capacity that nobody can read is unknown, not zero", async ({
  page,
  context,
}) => {
  await context.setExtraHTTPHeaders({
    "X-API-Key": process.env.CAPACITY_TEST_CREDENTIAL ?? "",
  });
  await page.setViewportSize({ width: 390, height: 840 });
  await page.goto("/#/scheduling");
  const panel = page.locator("[data-capacity-report]");
  await panel.locator("summary").first().click({ timeout: 6000 });
  // The reservation saved by the editor test above has no cluster configured for reading.
  const cluster = panel.locator("[data-cluster-report=compute]");
  await expect(cluster).toContainText("Free capacity is unknown");
  await expect(cluster).toContainText("Limit · 0 CPUs");
  await expect(cluster).not.toContainText("Free now");
  await panel.getByRole("button", { name: "Refresh capacity" }).click();
  await expect(panel.getByRole("status")).toHaveText("");
  expect(
    await panel.evaluate((e) => e.scrollWidth - e.clientWidth),
  ).toBeLessThanOrEqual(1);
});
