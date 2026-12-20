import { defineConfig } from "@playwright/test";
import { playwrightPaths } from "./scripts/test-workspace.cjs";

const paths = playwrightPaths("technical-r2");
// Pure renderer/contract tests. No dev server, provider or production listener.
export default defineConfig({
  testDir: "./e2e",
  testMatch: ["cmf-cci-contract.spec.ts", "tw-technical-menu-contract.spec.ts"],
  workers: 1,
  reporter: [["list"], ["json", { outputFile: paths.jsonFile }]],
  outputDir: paths.outputDir,
});
