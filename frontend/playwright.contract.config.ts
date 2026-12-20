import { defineConfig } from "@playwright/test";
import { playwrightPaths } from "./scripts/test-workspace.cjs";

const paths = playwrightPaths("contract");
export default defineConfig({
  testDir: "./e2e",
  testMatch: "**/*-contract.spec.ts",
  // The settings screen navigates to /research and runs with the smoke server.
  testIgnore: "**/screening-settings-contract.spec.ts",
  outputDir: paths.outputDir,
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  timeout: 15_000,
});
