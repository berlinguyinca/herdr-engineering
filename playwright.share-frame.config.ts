import { defineConfig } from "playwright/test";

export default defineConfig({
  testDir: "./tests/playwright",
  testMatch: "share-frame.spec.ts",
  workers: 1,
  timeout: 30000,
  outputDir: ".superpowers/share-frame-playwright",
});
