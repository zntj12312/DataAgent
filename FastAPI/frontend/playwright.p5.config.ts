import { defineConfig } from "@playwright/test"

export default defineConfig({
  testDir: "./tests",
  testMatch: /dataagent-p5\.spec\.ts$/,
  retries: 0,
  timeout: 180_000,
  expect: { timeout: 8000 },
  reporter: "line",
  use: {
    baseURL: process.env.P5_BROWSER_BASE,
    browserName: "chromium",
    actionTimeout: 15_000,
    navigationTimeout: 20_000,
    launchOptions: { executablePath: process.env.P5_CHROMIUM_EXECUTABLE },
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
})
