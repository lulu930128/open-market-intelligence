import { defineConfig } from "@playwright/test";

// Pure contracts plus an isolated rendered-SVG browser check; no server/provider.
export default defineConfig({
  testDir: "./e2e",
  testMatch: ["technical-r2bc-contract.spec.ts", "cmf-cci-contract.spec.ts", "tw-technical-menu-contract.spec.ts"],
  workers: 1,
  reporter: [["list"], ["json", { outputFile: "../docs/exec-plans/active/technical-mcp-integration-20261112/evidence/r2bc-20261112/continuation/frontend.json" }]],
  outputDir: "../docs/exec-plans/active/technical-mcp-integration-20261112/evidence/r2bc-20261112/continuation/playwright-results",
});
