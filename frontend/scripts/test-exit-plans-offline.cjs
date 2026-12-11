/* Isolated React/Playwright interaction test. No listener or real Backend. */
/* eslint-disable @typescript-eslint/no-require-imports */
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const { webpack } = require("next/dist/compiled/webpack/webpack");
const { chromium } = require("@playwright/test");

async function main() {
  const root = path.resolve(__dirname, "..");
  const out = path.resolve(process.argv[2] || path.join(root, ".tmp/exit-plans-ui"));
  fs.mkdirSync(out, { recursive: true });
  const component = path.join(root, "src/components/order-desk/ExitPlans.tsx");
  const entry = path.join(out, "entry.js");
  const loader = path.join(out, "loader.cjs");
  fs.writeFileSync(entry, `globalThis.process={env:{}};const React=require('react');require('react-dom/client').createRoot(document.getElementById('root')).render(React.createElement(require(${JSON.stringify(component)}).default));`);
  fs.writeFileSync(loader, `const ts=require(${JSON.stringify(require.resolve("typescript"))});module.exports=function(source){if(this.resourcePath.endsWith('.css')){const names=[...source.matchAll(/\\.([A-Za-z][A-Za-z0-9_]*)/g)].map(m=>m[1]);return 'const s=document.createElement("style");s.textContent='+JSON.stringify(source)+';document.head.appendChild(s);module.exports='+JSON.stringify(Object.fromEntries(names.map(n=>[n,n])))+';';}return ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText;};`);
  await new Promise((resolve, reject) => {
    const compiler = webpack({ mode: "development", target: "web", entry, devtool: false,
      output: { path: out, filename: "bundle.js" },
      resolve: { extensions: [".tsx", ".ts", ".js"], modules: [path.join(root, "node_modules")], alias: { "@": path.join(root, "src") } },
      module: { rules: [{ test: /\.(tsx?|css)$/, exclude: /node_modules/, use: loader }] },
    });
    compiler.run((error, stats) => compiler.close(() => error || stats.hasErrors()
      ? reject(error || new Error(stats.toString({ all: false, errors: true }))) : resolve()));
  });
  const css = fs.readFileSync(path.join(root, "src/app/globals.css"), "utf8");
  const tokens = fs.readFileSync(require.resolve("tailwindcss/preflight.css"), "utf8")
    + css.slice(css.indexOf(":root {"), css.indexOf("}", css.indexOf(":root {")) + 1);
  const fixture = { contract: "omi.exit-plan.v1", plan: { plan_id: "fixture-8227", symbol: "8227", venue: "TPEX",
    lot: "Odd", quantity: 300, cost_basis: "199", valid_from: "2026-11-10", valid_until: "2026-12-31" },
    digest: "a".repeat(64), revision: 1, lifecycle: "DRAFT", state: "DRAFT", effects_enabled: false,
    control_receipts: [], reason: "MARKET_EVIDENCE_MISSING", market_evidence: null, cash_inventory: { sellable_status: "UNVERIFIED" },
    legs: ["229", "239", "246"].map((price, i) => ({ leg_id: `tp${i}`, quantity: 100, limit_price: price,
      filled_shares: 0, remaining_shares: 100, state: "WAITING_VALID_PRICE", orders: [] })) };
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1100 } });
    const errors = [], calls = [];
    const statusReads = [];
    let releaseUS;
    const waitingUS = new Promise(resolve => { releaseUS = resolve; });
    let failPause = false, rejectCreate = true, uncertainCreate = false;
    page.on("pageerror", error => errors.push(String(error)));
    await page.route("**/*", async route => {
      const request = route.request(); const url = new URL(request.url());
      if (url.hostname !== "exit-plan.invalid") throw new Error("Unexpected network destination");
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: `<html lang="zh-Hant"><head><meta charset="utf-8"><style>${tokens}body{margin:0}</style></head><body><div id="root"></div></body></html>` });
      if (url.pathname === "/omi-data/research/conditional-candidates/desk/status") {
        assert.equal(request.method(), "GET");
        const market = url.searchParams.get("market");
        statusReads.push(market);
        if (market === "US") { await waitingUS; return route.fulfill({ status: 503, json: { detail: { code: "EXECUTOR_UNAVAILABLE" } } }); }
        assert.equal(market, "TW");
        return route.fulfill({ json: { pid: 23, broker_session: "CONNECTED",
          connection: { market, actual: "ONLINE", foreground_admission: { state: "READY" } } } });
      }
      if (!url.pathname.startsWith("/omi-data/research/conditional-candidates/exit-plans")) return route.abort();
      calls.push({ path: url.pathname, method: request.method(), body: request.postDataJSON() });
      if (request.method() === "GET") return route.fulfill({ json: { plans: [fixture] } });
      if (request.method() === "POST" && url.pathname.endsWith("/exit-plans") && rejectCreate) {
        rejectCreate = false;
        return route.fulfill({ status: 422, json: { detail: { code: "PLAN_QUANTITY_MISMATCH" } } });
      }
      if (request.method() === "POST" && url.pathname.endsWith("/exit-plans") && uncertainCreate) {
        fixture.plan = request.postDataJSON();
        return route.fulfill({ status: 503, json: { detail: { code: "EXECUTOR_RESPONSE_UNKNOWN" } } });
      }
      if (url.pathname.endsWith("/arm")) {
        const body = request.postDataJSON();
        assert.equal(body.expected_digest, fixture.digest); assert.equal(body.expected_revision, 1);
        assert.match(body.request_id, /^[a-f0-9-]{36}$/);
        fixture.lifecycle = "ARMED"; fixture.state = "WAITING_VALID_PRICE"; fixture.revision = 2;
      }
      if (url.pathname.endsWith("/pause") && failPause) return route.fulfill({ status: 503, json: { detail: { code: "EXECUTOR_RESPONSE_UNKNOWN" } } });
      return route.fulfill({ json: fixture });
    });
    await page.goto("https://exit-plan.invalid/");
    await page.addScriptTag({ content: fs.readFileSync(path.join(out, "bundle.js"), "utf8") });
    await page.getByRole("heading", { name: "持股退出計畫" }).waitFor();
    assert.deepEqual(statusReads, []);
    await page.getByRole("button", { name: "讀取美股連線" }).click();
    await page.getByRole("button", { name: "讀取台股連線" }).click();
    await page.getByText("ONLINE · SDK CONNECTED · PID 23", { exact: false }).waitFor();
    assert.equal(await page.getByRole("button", { name: "讀取美股連線" }).isDisabled(), true);
    releaseUS();
    await page.waitForFunction(() =>
      [...document.querySelectorAll("button")].some(b => b.textContent === "讀取美股連線" && !b.disabled));
    assert.deepEqual(statusReads, ["US", "TW"]);
    await page.getByRole("button", { name: "讀取計畫", exact: true }).click();
    await page.getByText("正式派送開關未啟用", { exact: false }).waitFor();
    assert.equal(await page.getByRole("button", { name: "啟用賣出計畫", exact: true }).isDisabled(), true);
    await page.screenshot({ path: path.join(out, "desktop.png"), fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: path.join(out, "mobile.png"), fullPage: true });
    await page.getByRole("button", { name: "移除此筆", exact: true }).first().click();
    assert.equal(await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).isDisabled(), true);
    await page.getByRole("button", { name: "新增固定股數目標" }).click();
    assert.equal(await page.getByLabel(/第 .* 筆限價/).count(), 3);
    await page.getByRole("combobox", { name: /委託單位/ }).selectOption("Common");
    assert.equal(await page.getByLabel("計畫總股數", { exact: true }).inputValue(), "1000");
    assert.equal(await page.getByLabel(/第 .* 筆限價/).count(), 1);
    await page.getByLabel("起始交易日期", { exact: true }).fill("2026-11-10");
    await page.getByLabel("最後有效日期", { exact: true }).fill("2026-12-31");
    await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).click();
    await page.getByText("本次要求已被拒絕", { exact: false }).waitFor();
    assert.equal(await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).isEnabled(), true);
    await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).click();
    await page.waitForFunction(() => !document.querySelector("fieldset").disabled);
    await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).click();
    await page.waitForFunction(() => !document.querySelector("fieldset").disabled);
    const creates = calls.filter(call => call.method === "POST" && call.path.endsWith("/exit-plans"));
    assert.equal(creates.length, 3);
    assert.equal(creates[0].body.plan_id, creates[1].body.plan_id);
    assert.notEqual(creates[1].body.plan_id, creates[2].body.plan_id);
    fixture.effects_enabled = true;
    await page.getByRole("button", { name: "讀取計畫", exact: true }).click();
    await page.getByRole("button", { name: "啟用賣出計畫", exact: true }).click();
    assert.equal(calls.filter(call => call.path.endsWith("/arm")).length, 0);
    await page.getByRole("button", { name: "確認版本 1 並啟用" }).click();
    await page.getByRole("button", { name: "暫停新增委託", exact: true }).waitFor();
    failPause = true;
    await page.getByRole("button", { name: "暫停新增委託", exact: true }).click();
    await page.getByText("本頁已鎖住後續變更", { exact: false }).waitFor();
    assert.equal(await page.getByRole("button", { name: "暫停新增委託", exact: true }).isDisabled(), true);
    assert.equal(calls.filter(call => call.path.endsWith("/pause")).length, 1);
    assert.equal(calls.filter(call => call.path.endsWith("/arm")).length, 1);
    await page.getByRole("button", { name: "讀取計畫", exact: true }).click();
    assert.equal(await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).isDisabled(), true);
    await page.getByRole("button", { name: "核對原操作" }).click();
    await page.getByText("尚未讀回符合原識別碼", { exact: false }).waitFor();
    const pause = calls.find(call => call.path.endsWith("/pause"));
    fixture.control_receipts.push({ action: "pause", request_id: pause.body.request_id,
      digest: pause.body.expected_digest, expected_revision: pause.body.expected_revision });
    fixture.lifecycle = "PAUSED"; fixture.state = "PAUSED";
    await page.getByRole("button", { name: "核對原操作" }).click();
    await page.waitForFunction(() => !document.querySelector("fieldset").disabled);
    assert.equal(calls.filter(call => call.path.endsWith("/pause")).length, 1);
    uncertainCreate = true;
    await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).click();
    await page.getByText("本頁已鎖住後續變更", { exact: false }).waitFor();
    const createCount = calls.filter(call => call.method === "POST" && call.path.endsWith("/exit-plans")).length;
    await page.getByRole("button", { name: "讀取計畫", exact: true }).click();
    assert.equal(await page.getByRole("button", { name: "儲存賣出草稿（未啟用）" }).isDisabled(), true);
    await page.getByRole("button", { name: "核對原操作" }).click();
    await page.waitForFunction(() => !document.querySelector("fieldset").disabled);
    assert.equal(calls.filter(call => call.method === "POST" && call.path.endsWith("/exit-plans")).length, createCount);
    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(out, "receipt.json"), JSON.stringify({ status: "PASS", surface: "ISOLATED_REACT_FAKE_HTTP",
      server_started: false, real_backend_calls: 0, independent_status_reads: statusReads, checks: ["default disabled", "390px no overflow", "Common one leg",
        "two-step arm with exact revision/digest/request", "known 422 remains editable", "new create identity after success",
        "leg add/remove/sum", "UNKNOWN latch clears on exact receipt/draft content only; no resend", "zero browser errors"], calls }, null, 2));
    console.log("PASS: isolated React UI, fake HTTP only; no server or real broker.");
  } finally { await browser.close(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
