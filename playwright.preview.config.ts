import { defineConfig } from "playwright/test";

export default defineConfig({
  testDir: "./tests/playwright",
  testMatch: "scheduler-preview.spec.ts",
  workers: 1,
  outputDir: ".herdr-test/preview-browser",
  use: { baseURL: process.env.PREVIEW_TEST_URL },
});
