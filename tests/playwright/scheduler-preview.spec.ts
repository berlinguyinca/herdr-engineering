import { test, expect } from "playwright/test";

test("placement preview never claims a launch or a queue entry", async ({
  page,
}) => {
  const key = process.env.PREVIEW_TEST_KEY;
  if (!key || !process.env.PREVIEW_TEST_URL?.startsWith("http://127.0.0.1:"))
    throw new Error("Run from test_scheduler_preview_browser.py");
  await page.setExtraHTTPHeaders({ "X-API-Key": key });
  await page.goto("/#/scheduling");
  await expect(page.locator("[data-scheduler-admission]")).toContainText(
    "disabled",
  );
  const form = page.locator("[data-scheduler-plan]");
  const output = form.locator("output");
  await form.getByLabel("CPU cores").fill("128");
  await form.getByRole("button").click();
  await expect(output).toContainText("No eligible host");
  await expect(output).toContainText("Nothing was queued or launched");
  await form.getByLabel("CPU cores").fill("1");
  await expect(output).toBeEmpty();
  await form.getByRole("button").click();
  await expect(output).toContainText("Would select preview-host");
  await expect(output).toContainText("Nothing was queued or launched");
});
