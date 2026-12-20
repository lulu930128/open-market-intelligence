/* eslint-disable @typescript-eslint/no-require-imports */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { configureTestApi, frontend, playwrightPaths, testOutput, testRun } = require("./test-workspace.cjs");

test("ordinary API settings cannot connect an isolated build to the daily backend", () => {
  const env = { API_PROXY_TARGET: "http://127.0.0.1:8400", NEXT_PUBLIC_API_BASE_URL: "https://example.invalid",
    OMI_ORDER_DESK_FAKE_PORT: "38414" };
  configureTestApi("smoke", env);
  assert.deepEqual(env, { API_PROXY_TARGET: "http://127.0.0.1:9" });
  env.PLAYWRIGHT_API_PROXY_TARGET = "http://127.0.0.1:38123";
  configureTestApi("smoke", env);
  assert.equal(env.API_PROXY_TARGET, env.PLAYWRIGHT_API_PROXY_TARGET);
  configureTestApi("order-desk", env);
  assert.equal(env.API_PROXY_TARGET, "http://127.0.0.1:9");
});

test("Playwright owns distinct per-suite result folders below this run", () => {
  const run = testRun();
  const env = { PLAYWRIGHT_HTML_OUTPUT_DIR: frontend, PLAYWRIGHT_JSON_OUTPUT_FILE: frontend };
  const suite = playwrightPaths("smoke", env);
  assert.equal(env.PLAYWRIGHT_HTML_OUTPUT_DIR, suite.reportDir);
  assert.equal(env.PLAYWRIGHT_JSON_OUTPUT_FILE, suite.jsonFile);
  assert.equal(path.dirname(env.PLAYWRIGHT_LAST_RUN_OUTPUT_FILE), suite.outputDir);
  assert.equal(suite.outputDir, path.join(run, "playwright", "smoke", "results"));
  assert.equal(suite.reportDir, path.join(run, "playwright", "smoke", "html"));
  assert.equal(suite.jsonFile, path.join(run, "playwright", "smoke", "report.json"));
  assert.equal(suite.preview, path.join(run, "preview", "smoke", "frontend"));
  assert.notEqual(suite.outputDir, playwrightPaths("order-desk").outputDir);
  for (const value of ["../out", "", testRun(), frontend]) assert.throws(() => testOutput(value));
  assert.throws(() => playwrightPaths("../bad"));
});

test("missing, parent and foreign run settings fail before writes", () => {
  const original = testRun();
  try {
    for (const value of ["", ".", path.dirname(original), path.join(frontend, path.basename(original))]) {
      process.env.PROJECT_TEST_TEMP = value;
      assert.throws(testRun, /ProjectTestTemp/);
    }
  } finally {
    process.env.PROJECT_TEST_TEMP = original;
  }
});

test("a redirected folder must never become the Playwright output", () => {
  const root = fs.mkdtempSync(testOutput("links-"));
  const target = path.join(root, "keep");
  const link = path.join(root, "alias");
  fs.mkdirSync(target);
  fs.symlinkSync(target, link, process.platform === "win32" ? "junction" : "dir");
  try {
    assert.throws(() => testOutput(link, "results"), /link|junction/);
    assert.deepEqual(fs.readdirSync(target), []);
  } finally {
    fs.unlinkSync(link);
  }
  assert.ok(fs.existsSync(target));
});
