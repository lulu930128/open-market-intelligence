/* Shared by Playwright's TypeScript configs and standalone Node diagnostics. */
/* eslint-disable @typescript-eslint/no-require-imports */
const fs = require("node:fs");
const path = require("node:path");

const frontend = path.resolve(__dirname, "..");
const temp = path.resolve(frontend, "..", "temp");

function testRun() {
  const run = process.env.PROJECT_TEST_TEMP;
  if (!run || !path.isAbsolute(run) || path.relative(temp, path.dirname(run)) ||
      !/^run-[a-f0-9]{32}$/i.test(path.basename(run)) ||
      !fs.statSync(run, { throwIfNoEntry: false })?.isDirectory() ||
      path.relative(run, fs.realpathSync.native(run))) {
    throw new Error("Use scripts/run-safe-validation.ps1 or ProjectTestTemp.ps1 with the OMI project root.");
  }
  return path.resolve(run);
}

/** Playwright clears its output directory. It must never own the run or an alias outside it. */
function testOutput(...parts) {
  const run = testRun();
  const output = path.resolve(run, ...parts);
  const relative = path.relative(run, output);
  if (!relative || path.isAbsolute(relative) || relative.split(path.sep)[0] === "..") {
    throw new Error("Test output must be below PROJECT_TEST_TEMP");
  }
  let current = run;
  for (const part of relative.split(path.sep)) {
    current = path.join(current, part);
    const stat = fs.lstatSync(current, { throwIfNoEntry: false });
    if (!stat) break;
    if (stat.isSymbolicLink() || path.relative(current, fs.realpathSync.native(current))) {
      throw new Error("Test output cannot use a link or junction");
    }
  }
  return output;
}

function playwrightPaths(suite, env = process.env) {
  if (!/^[a-z0-9-]+$/.test(suite)) throw new Error("Invalid Playwright suite");
  const paths = {
    outputDir: testOutput("playwright", suite, "results"),
    reportDir: testOutput("playwright", suite, "html"),
    jsonFile: testOutput("playwright", suite, "report.json"),
    preview: testOutput("preview", suite, "frontend"),
  };
  // Reporter environment settings take precedence over the TypeScript config.
  // Keep inherited overrides from redirecting a reporter or clearing another tree.
  env.PLAYWRIGHT_HTML_OUTPUT_DIR = paths.reportDir;
  env.PLAYWRIGHT_JSON_OUTPUT_FILE = paths.jsonFile;
  env.PLAYWRIGHT_LAST_RUN_OUTPUT_FILE = path.join(paths.outputDir, ".last-run.json");
  return paths;
}

// Next resolves rewrites at build time. The browser and the preview server
// must use the same isolated target, even on a developer's running host.
function configureTestApi(suite, env = process.env) {
  const explicit = suite === "smoke" && env.PLAYWRIGHT_API_PROXY_TARGET?.trim();
  env.API_PROXY_TARGET = explicit || "http://127.0.0.1:9";
  delete env.NEXT_PUBLIC_API_BASE_URL;
  delete env.OMI_ORDER_DESK_FAKE_PORT;
}

module.exports = { frontend, testRun, testOutput, playwrightPaths, configureTestApi };
