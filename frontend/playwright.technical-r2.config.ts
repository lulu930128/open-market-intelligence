import { defineConfig } from "@playwright/test";

// Pure renderer/contract tests. No dev server, provider or production listener.
export default defineConfig({
  testDir: "./e2e",
  testMatch: ["cmf-cci-contract.spec.ts", "tw-technical-menu-contract.spec.ts"],
  workers: 1,
  reporter: [["list"], ["json", { outputFile: "../docs/exec-plans/active/technical-mcp-integration-20261112/evidence/followup-20261112/r2-frontend.json" }]],
  outputDir: "../docs/exec-plans/active/technical-mcp-integration-20261112/evidence/followup-20261112/playwright-results",
});
