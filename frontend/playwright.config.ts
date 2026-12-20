import { defineConfig, devices } from "@playwright/test";
import { configureTestApi, playwrightPaths } from "./scripts/test-workspace.cjs";

const paths = playwrightPaths("smoke");
const port = Number(process.env.PLAYWRIGHT_PORT ?? 3100);
const host = process.env.PLAYWRIGHT_HOST ?? "127.0.0.1";
const baseURL = `http://${host}:${port}`;
const serverMode = process.env.PLAYWRIGHT_SERVER_MODE || (process.env.CI ? "production" : "development");
const reuseExistingServer = process.env.PLAYWRIGHT_REUSE_EXISTING_SERVER === "1";
const serverCommand = serverMode === "production"
  ? `npm run start:e2e-production -- --hostname ${host} --port ${port}`
  : `node scripts/test-frontend.mjs dev --hostname ${host} --port ${port}`;
configureTestApi("smoke");

export default defineConfig({
  testDir: "./e2e",
  // The desk requires a dedicated fake execution service and a second server.
  testIgnore: "**/order-desk*.spec.ts",
  outputDir: paths.outputDir,
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 2 : 0,
  reporter: process.env.CI
    ? [
        ["github"],
        ["html", { open: "never", outputFolder: paths.reportDir }],
      ]
    : "list",
  timeout: 45_000,
  use: {
    ...devices["Desktop Chrome"],
    baseURL,
    ...(process.env.CI ? {} : { channel: "chrome" as const }),
    trace: "on-first-retry",
    screenshot: "only-on-failure",
    video: process.env.CI ? "retain-on-failure" : "off",
  },
  webServer: {
    command: serverCommand,
    cwd: __dirname,
    url: baseURL,
    reuseExistingServer,
    timeout: 120_000,
  },
});
