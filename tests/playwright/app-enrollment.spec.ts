import { test, expect } from "playwright/test";

for (const width of [390, 1440]) {
  test(`workspace and app enrollment at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 840 });
    await page.goto("/#/overview");
    await expect(page.locator("[data-overview=sessions]")).toBeVisible();
    await expect(page.locator("[data-overview=missions]")).toHaveCount(0);
    await page.goto("/#/herd");
    await expect(page.locator("#subnav")).not.toContainText("Missions");
    await expect(page.locator("#view")).toContainText(
      "Workspace: Release desk",
    );
    await page.goto("/#/herd/session/agent");
    await expect(page.locator("#session-workspace")).toContainText(
      "Release desk",
    );
    await expect(page.locator("#session-mission")).toHaveCount(0);
    await page.goto("/#/analytics");
    await expect(
      page.locator("[data-analytics-panel=distribution]"),
    ).toBeVisible();
    await expect(page.locator("#view")).not.toContainText("Completion");
    await expect(
      page.locator('[data-field="models.total_sessions"]'),
    ).toHaveText("1");
    await expect(page.locator("[data-analytics-links] a")).toHaveCount(4);
    await expect(page.locator('a[href="#/analytics/stages"]')).toHaveCount(0);
    await page.getByRole("link", { name: "View session status" }).click();
    await expect(page.locator("[data-session-status]")).toContainText("working");
    await expect(page.locator('[data-field="sessions.total"]')).toHaveText("1");
    await page.getByRole("link", { name: "Inspect agents" }).click();
    await expect(page).toHaveURL(/#\/herd$/);
    await page.goto("/#/settings");
    await page.getByText("Connect the HerdR app").click();
    await page.getByRole("button", { name: "Show enrollment codes" }).click();
    const selector = page.getByLabel("Computer to connect");
    await expect(selector.locator("option")).toHaveCount(3);
    const link = page.getByRole("link", { name: "Open in HerdR" });
    const addresses = async () =>
      new URL((await link.getAttribute("href"))!).searchParams.getAll(
        "address",
      );
    expect(await addresses()).toEqual([
      "https://laptop.example:443",
      "http://desktop.example.ts.net:29990",
    ]);
    await selector.selectOption({ label: "Laptop" });
    expect(await addresses()).toEqual(["https://laptop.example:443"]);
    await expect(page.getByLabel("Setup link", { exact: true })).toHaveValue(
      (await link.getAttribute("href"))!,
    );
    const qr = page.getByRole("img", {
      name: "HerdR enrollment code for Laptop",
    });
    await expect
      .poll(() => qr.evaluate((img: HTMLImageElement) => img.naturalWidth))
      .toBeGreaterThan(100);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(width);
    await page.getByText("Connect the HerdR app").click();
    await expect(qr).toHaveCount(0);
  });
}
