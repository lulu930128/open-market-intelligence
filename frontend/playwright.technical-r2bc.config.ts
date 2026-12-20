import { defineConfig } from "@playwright/test";
import { playwrightPaths } from "./scripts/test-workspace.cjs";

const paths = playwrightPaths("technical-r2bc");
// Pure contracts plus an isolated rendered-SVG browser check; no server/provider.
export default defineConfig({
  testDir: "./e2e",
  testMatch: ["technical-r2bc-contract.spec.ts", "cmf-cci-contract.spec.ts", "tw-technical-menu-contract.spec.ts"],
  workers: 1,
  reporter: [["list"], ["json", { outputFile: paths.jsonFile }]],
  outputDir: paths.outputDir,
});
