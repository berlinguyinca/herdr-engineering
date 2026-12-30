import { defineConfig } from "playwright/test";

export default defineConfig({
  testDir: "./tests/playwright",
  testMatch: "app-enrollment.spec.ts",
  workers: 1,
  outputDir: ".herdr-test/enrollment-results",
  use: { baseURL: "http://127.0.0.1:18768" },
  webServer: {
    command: "python3 tests/playwright/enrollment-server.py",
    url: "http://127.0.0.1:18768/api/v1/health",
    reuseExistingServer: false,
  },
});
