import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./checks",
  outputDir: "./results/artifacts",
  workers: Number(process.env.PW_WORKERS ?? 1),
  retries: 0,
  timeout: 30_000,
  // Dev servers compile routes on first hit; the boot layer warms routes, this is the backstop.
  expect: { timeout: 10_000 },
  reporter: [["json", { outputFile: "./results/report.json" }], ["line"]],
  use: {
    baseURL: process.env.APP_URL ?? "http://web:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
});
