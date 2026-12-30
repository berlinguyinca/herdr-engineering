import { defineConfig } from "playwright/test";

export default defineConfig({
  testDir: "./tests/playwright",
  testMatch: "cluster-capacity.spec.ts",
  workers: 1,
  outputDir: ".herdr-test/capacity-browser",
  use: { baseURL: process.env.CAPACITY_TEST_URL },
});
