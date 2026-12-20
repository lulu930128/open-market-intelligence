import { expect, test, type Page } from "@playwright/test";
import type { NominationSnapshot, ProposalRead, ScreeningSignal } from "../src/types/researchTrade";
import currentScreening from "./fixtures/consolidation.json";
import { stockGroupedProjection, stockProposalGroups } from "./fixtures/stock-proposal-groups";

const api = "/api/research/trade-proposals";
const asOf = "2026-11-05T09:00:00Z";

function proposal(symbol = "2330", name = "台積電", direction: 1 | -1 = 1): ProposalRead {
  const snapshot: NominationSnapshot = {
    price_map: { payload: { stock_id: symbol, stock_name: name } },
    request: { nomination_origin: "OMI_SCREEN", horizon_sessions: 10 },
    assessment: { status: "qualified", reason_codes: ["SYNTHETIC_COVERAGE_LIMIT"] },
    selected_zones: [{ lower_bound: 99.123456, upper_bound: 100, zone_id: "test-zone" }],
    discovery: { sample_only: true, research_sample_only: true, coverage: { quality_status: "partial" } },
  };
  return {
    status: "proposed", valid_from_date: "2026-11-06", valid_until_date: "2026-11-19", eligibility: null,
    setup_evaluation: { status: "partial", gross_risk: "1234.56789", net_stop_loss: null,
      target_scenarios: [{ gross_rr: "11.3333333333333333333", net_rr: null }], missing_costs: ["commission_rate"] },
    proposal: {
      market: "TW", contract_version: "research.trade_proposal.v1", creation_id: `test-${symbol}`, revision_id: `revision-${symbol}`, revision: 1, supersedes: null, symbol,
      strategy: { version: "test", direction, mode: "aggressive", entry_rule: "at_or_below", entry_price: 99.123456,
        stop_price: 95, targets: [{ price: 110, fraction: 1 }], shares: 1000, thesis: "測試研究假設", counter_evidence: ["測試失效條件"],
        paper_eligibility: "test", qualification_refs: [] }, costs: { version: "test" }, recorded_at: asOf, effective_at: asOf,
      change_reason: "synthetic fixture", evidence_hash: "test", initial_risk_amount: 4123.456, calendar_verified: false, planned_trade_dates: [],
      evidence: { as_of_trade_date: "2026-11-05", cutoff: asOf, price_basis: "raw",
        items: [{ source_ref: "research.stock_nomination.v1", source_available_at: asOf, received_at: asOf, data_revision: "test", snapshot_json: JSON.stringify(snapshot) }] },
    },
  };
}

async function mockResearch(page: Page, items = [proposal(), proposal("3481", "群創", -1)], failList = false, fixedSymbols: string[] = []) {
  const writes: string[] = [];
  // Every API request is intercepted. These UI checks never write to the live journal.
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const request = route.request();
    if (request.method() !== "GET") {
      writes.push(request.url());
      return route.fulfill({ status: 409, json: { detail: "Synthetic read-only test" } });
    }
    const path = new URL(request.url()).pathname.replace(/^\/omi-data(?=\/)/, "/api");
    const params = new URL(request.url()).searchParams;
    if (path.endsWith("/fixed-postclose")) return route.fulfill({ json: { basis: null, session_recorded: false, items: [], has_more: false } });
    if (path.endsWith("/fixed-stocks")) return route.fulfill({ json: { revision: "a".repeat(64), stocks: [] } });
    if (path === `${api}/us-watchlist-scan`) return route.fulfill({ json: { schedule: { enabled: true, state: "idle" }, job: null } });
    if (path === "/api/settings/observation-screening") return route.fulfill({ json: { settings: params.get("market") === "US" ? {
      automatic_analysis: true, minimum_score: 50, daily_weight: 1, weekly_weight: 1,
      factors: { trend: 3, momentum: 2, rsi: 1, directional_strength: 1, money_flow: 1 },
    } : currentScreening.settings } });
    const filtered = items.filter(item => (!params.get("market") || item.proposal.market === params.get("market"))
      && (!params.get("origin") || (item.workflow_origin ?? "OMI_SCREEN") === params.get("origin"))
      && (!params.get("direction") || (item.proposal.strategy.direction === 1 ? "long" : item.proposal.strategy.direction === -1 ? "short" : "neutral") === params.get("direction")));
    const offset = Number(params.get("offset") ?? 0);
    if (path === api) {
      if (failList) return route.fulfill({ status: 503, json: { detail: "Synthetic list unavailable" } });
      const groups = stockProposalGroups(filtered.map(read => {
          const p = read.proposal;
          let frozen: NominationSnapshot = {};
          try {
            const parsed: unknown = JSON.parse(p.evidence.items[0].snapshot_json);
            if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) frozen = parsed as NominationSnapshot;
          } catch { /* Malformed detail fixture has no list identity. */ }
          return { creation_id: p.creation_id, revision_id: p.revision_id, revision: p.revision,
            market: p.market, symbol: p.symbol, stock_name: frozen.price_map?.payload?.stock_id === p.symbol ? frozen.price_map.payload.stock_name ?? null
              : frozen.identity?.stock_id === p.symbol ? frozen.identity.stock_name ?? null : null,
            direction: p.strategy.direction === 1 ? "long" : p.strategy.direction === -1 ? "short" : "neutral", status: read.status,
            workflow_origin: read.workflow_origin ?? frozen.request?.nomination_origin,
            as_of_trade_date: p.evidence.as_of_trade_date, cutoff: p.evidence.cutoff,
            recorded_at: p.recorded_at, effective_at: p.effective_at, evidence_hash: p.evidence_hash,
            assessment_status: frozen.assessment?.status, reason_codes: frozen.assessment?.reason_codes ?? [] };
      }));
      const fixed = params.get("watchlist") === "fixed";
      const scoped = fixed ? fixedSymbols.map(symbol => groups.find(group => group.symbol === symbol) ?? {
        market: "TW", symbol, stock_name: null, scenarios: [],
        empty_reason: items.some(item => item.proposal.symbol === symbol) ? "no_matching_scenarios" : "no_saved_research",
      }) : groups;
      return route.fulfill({ json: { projection: stockGroupedProjection, evidence_included: false, execution_ready: false,
        watchlist: fixed ? "fixed" : null, as_of: asOf, items: scoped.slice(offset, offset + 20), limit: 20, offset,
        has_more: scoped.length > offset + 20 } });
    }
    const item = items.find(row => path.split("/")[4] === row.proposal.creation_id);
    if (item && path.endsWith("/program-analysis")) return route.fulfill({ json: null });
    if (item && path.endsWith("/revisions")) return route.fulfill({ json: { creation_id: item.proposal.creation_id, revisions: [item] } });
    if (item && path.endsWith("/monitor")) return route.fulfill({ json: {
      creation_id: item.proposal.creation_id, revision_id: item.proposal.revision_id, status: "DATA_BLOCKED", checked_at: asOf,
      reason_codes: ["SYNTHETIC_MISSING_QUOTE"], price_condition: "UNKNOWN", confirmation: "UNKNOWN", confirmation_basis: "test",
      quote: { freshness: { status: "missing" }, evidence: { value: null } },
      setup_evaluation: { status: "partial", missing_costs: ["commission_rate"], reason_codes: ["SYNTHETIC_CURRENT_COST_LIMIT"] },
      limitations: ["synthetic"], execution_ready: false,
    } });
    if (item) return route.fulfill({ json: item });
    return route.fulfill({ status: 503, json: { detail: "Synthetic unavailable" } });
  });
  return writes;
}

test("cross-asset reads preserve a failed snapshot and retry only on demand", async ({ page }) => {
  const writes = await mockResearch(page, []);
  let reads = 0;
  await page.route("**/resource-market/observation", async route => {
    expect(route.request().method()).toBe("GET");
    reads++;
    if (reads === 2) return route.fulfill({ status: 503, json: { detail: "offline fixture" } });
    return route.fulfill({ json: { generated_at: asOf, items: [{
      symbol: "GC", name: "黃金", group: "metals", status: "current", invalid_ohlc: 0,
      as_of: "2026-11-05", close: 1900 + reads, closes: [1890, 1900 + reads], unit: "USD",
    }] } });
  });
  await page.goto("/research");
  const watch = page.getByTestId("cross-asset-watch");
  const toggle = watch.locator("summary").first();
  const reload = watch.getByRole("button", { name: "重讀快取" });
  await expect(toggle).toBeVisible();
  expect(reads).toBe(0);
  await toggle.click();
  await expect(watch.locator("tbody")).toContainText("1,901");
  await reload.click();
  await expect(watch.getByRole("alert")).toContainText("前次快照");
  await expect(watch.locator("tbody")).toContainText("1,901");
  await expect(watch.getByRole("button", { name: /更新本組日線/ })).toBeDisabled();
  await reload.click();
  await expect(watch.locator("tbody")).toContainText("1,903");
  await expect(watch.getByRole("alert")).toHaveCount(0);
  await toggle.click();
  await expect(watch.locator("tbody")).not.toBeVisible();
  await toggle.click();
  await expect(watch.locator("tbody")).toContainText("1,904");
  expect(reads).toBe(4);
  expect(writes).toEqual([]);
});

test("swing reads hide the previous filter and reject mismatched markets", async ({ page }) => {
  const writes = await mockResearch(page, []);
  const requests: string[] = [];
  let release!: () => void;
  const blocked = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/trade-proposals/swing-board?*", async route => {
    expect(route.request().method()).toBe("GET");
    const query = new URL(route.request().url()).searchParams;
    const stage = query.get("stage")!;
    requests.push(stage);
    const index = requests.length;
    if (index === 2) await blocked;
    return route.fulfill({ json: {
      market: index === 2 ? "US" : "TW", basis: index === 1 ? "2026-11-04" : "2026-11-05",
      reviewed: 1, universe: 1, candidates: 0, range_evaluated: 0, quality: "complete",
      regime: { sample: 1, label: "觀察", sectors: [], breadth: null }, dropped: [], items: [],
    } });
  });
  await page.goto("/research");
  const board = page.getByTestId("swing-board");
  await board.locator("summary").first().click();
  await expect(board).toContainText("2026-11-04");
  await board.locator("select").first().selectOption("early");
  try {
    await expect(board).toContainText("讀取掃描結果");
    await expect(board).not.toContainText("2026-11-04");
  } finally { release(); }
  await expect(board).toContainText("排名讀取失敗");
  await board.getByRole("button", { name: "重讀排名" }).click();
  await expect(board).toContainText("2026-11-05");
  expect(requests).toEqual(["all", "early", "early"]);
  expect(writes).toEqual([]);
});

for (const width of [1440, 390]) test(`one stock card keeps independently selectable scenarios at ${width}px`, async ({ page }, testInfo) => {
  await page.setViewportSize({ width, height: 900 });
  const name = "長名稱".repeat(35);
  const long = proposal("2330", name);
  const short = proposal("2330", name, -1);
  short.proposal.creation_id = "same-stock-short";
  short.proposal.revision_id = "short-revision";
  short.proposal.revision = 2;
  short.proposal.evidence.as_of_trade_date = "2026-11-04";
  const neutral = proposal("2330", name);
  neutral.proposal = { ...neutral.proposal, contract_version: "research.observation.v1",
    creation_id: "same-stock-neutral", revision_id: "neutral-revision",
    strategy: { version: "tw.research.observation.v2", direction: 0, thesis: "中立情境", paper_eligibility: "ineligible", qualification_refs: [] },
    initial_risk_amount: null };
  const items = [long, ...Array.from({ length: 20 }, (_, index) => proposal(String(3500 + index), `股票${index}`)), short, neutral];
  const writes = await mockResearch(page, items);
  const mutations: unknown[] = [];
  const promotions: unknown[] = [];
  const listReads: URL[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.replace(/^\/omi-data(?=\/)/, "/api") === api) listReads.push(url);
  });
  await page.route("**/same-stock-short/promote", async route => {
    if (route.request().method() !== "POST") return route.fallback();
    promotions.push(route.request().postDataJSON());
    return route.fulfill({ json: { creation_id: "same-stock-short", revision_id: "short-revision",
      status: "PROMOTED", execution_ready: false, reason_codes: [], warnings: [], candidate: null } });
  });
  await page.route("**/same-stock-short", async route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    mutations.push(route.request().postDataJSON());
    items.splice(items.indexOf(short), 1);
    return route.fulfill({ json: { status: "deleted", creation_id: "same-stock-short", revision_id: "deleted", deleted_at: asOf } });
  });
  await page.goto("/research");
  const list = page.getByRole("list", { name: "已保存研究候選" });
  await expect(list.locator(":scope > li")).toHaveCount(20);
  const scenarios = list.getByRole("list", { name: "2330 研究情境" });
  await expect(scenarios.getByRole("button")).toHaveCount(3);
  const shortButton = scenarios.getByRole("button", { name: /做空.*v2.*2026-11-04/ });
  await shortButton.focus();
  await expect(shortButton).toBeFocused();
  await shortButton.press("Enter");
  await expect(shortButton).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("link", { name: "此提案連結" })).toHaveAttribute("href", /proposal_id=same-stock-short$/);
  const readsBeforePromotion = listReads.length;
  await page.getByRole("button", { name: "採用為條件候選", exact: true }).click();
  await expect(page.getByText("此版本已有候選，保留既有候選及手動修改。")).toBeVisible();
  await expect.poll(() => listReads.length - readsBeforePromotion).toBe(1);
  expect(promotions).toEqual([{ expected_revision_id: "short-revision", owner_id: "omi-research-ui" }]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath(`stock-groups-${width}.png`), fullPage: true });

  await page.getByRole("button", { name: "下一頁", exact: true }).click();
  await expect(list.locator(":scope > li")).toHaveCount(1);
  expect(listReads.at(-1)?.searchParams.get("as_of")).toBe(asOf);
  await expect(list.getByRole("button", { name: /2330/ })).toHaveCount(0);
  await page.getByRole("button", { name: "上一頁", exact: true }).click();
  await scenarios.getByRole("button", { name: /方向未明/ }).click();
  await expect(page.getByText("方向未明觀察", { exact: true })).toBeVisible();
  await expect(page.getByText("日線基準 2026-11-05", { exact: true }).last()).toBeVisible();
  await shortButton.click();
  await page.getByRole("button", { name: "刪除提案", exact: true }).click();
  await page.getByRole("button", { name: "確認刪除", exact: true }).click();
  await expect(scenarios.getByRole("button")).toHaveCount(2);
  await expect(page.getByRole("link", { name: "此提案連結" })).toHaveAttribute("href", /proposal_id=test-2330$/);
  expect(mutations).toEqual([{ expected_revision_id: "short-revision" }]);
  expect(writes).toEqual([]);
});

for (const width of [1280, 390]) test(`v2 plan shows ATR quality and observation management at ${width}px`, async ({ page }, testInfo) => {
  await page.setViewportSize({ width, height: 850 });
  const read = proposal();
  if (read.proposal.contract_version !== "research.trade_proposal.v1") throw new Error("Expected plan fixture");
  read.workflow_origin = "PROGRAM_NOMINATION";
  const p = read.proposal;
  p.mid_swing = { profile: "mid_swing", holding_sessions: 40, entry_validity_sessions: 5,
    holding_clock: "simulated_fill_inclusive", stop_policy: "fixed_structural" };
  p.strategy.management = { version: 2, entry_atr: 2, after_first_target: "breakeven",
    trailing_atr: 2.5, time_exit_sessions: null, close_invalidation_level: 98 };
  const snapshot: NominationSnapshot = JSON.parse(p.evidence.items[0].snapshot_json);
  snapshot.screening_setup = { weighted_gross_rr: "2", limitations: ["NET_RR_UNKNOWN"],
    risk: { exit_shares: [500, 500], gross_stop_risk_twd: "4000", risk_budget_twd: "10000" },
    quality: { stop_distance_atr: 2, target_distances_atr: [2.5, 4], target_rr: [1.25, 2],
      first_target_then_original_stop_gross_pnl: 500, average_turnover_twd: 100000000,
      intervening_obstacles: [{ lower_bound: 106, upper_bound: 107, labels: ["衍生比例"] }],
      net_qualification: "unknown", market_context: "unknown", portfolio_exposure: "unknown" } };
  p.evidence.items[0].snapshot_json = JSON.stringify(snapshot);
  const writes = await mockResearch(page, [read]);
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto("/research");
  await expect(page.getByText("停損距離（ATR）", { exact: true })).toBeVisible();
  await expect(page.getByText("觀察到期仍持有時保留未結案", { exact: false })).toBeVisible();
  await expect(page.getByText("未啟用強制時間退出", { exact: false })).toBeVisible();
  await expect(page.getByText("目標前的衍生參考區", { exact: false })).toContainText("106～107");
  await expect(page.getByText("第三個交易日開盤自動移除", { exact: false })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  expect(errors).toEqual([]);
  expect(writes).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath(`quality-plan-${width}.png`), fullPage: true });
});

test("names, bounded precision, selection and editing retain original evidence", async ({ page }) => {
  const writes = await mockResearch(page);
  await page.goto("/research");
  const list = page.getByRole("list", { name: "已保存研究候選" });
  await expect(list.getByRole("button", { name: /台積電.*2330/ })).toBeVisible();
  await expect(page.getByRole("heading", { name: "台積電 2330" })).toBeVisible();
  await expect(list).not.toContainText("11.333333");
  await expect(page.getByText("11.33", { exact: true }).first()).toBeVisible();
  await expect(page.locator("dl[aria-label='已保存研究價位']")).toContainText("未提供"); // absent TP2
  await expect(page.getByText("SYNTHETIC_MISSING_QUOTE", { exact: false })).toBeVisible();
  await expect(page.getByText("當前情境計算限制：SYNTHETIC_CURRENT_COST_LIMIT", { exact: true })).toBeVisible();
  await expect(page.getByText("僅樣本，非完整市場研究", { exact: false })).toBeVisible();
  await expect(page.getByLabel("股票代號（1～5 檔）")).toBeHidden();
  await page.locator("summary").filter({ hasText: "指定股票研究" }).click();
  await expect(page.getByLabel("股票代號（1～5 檔）")).toBeVisible();
  await page.getByRole("button", { name: "修改提案", exact: true }).click();
  await expect(page.getByLabel("Entry", { exact: true })).toHaveValue("99.123456");
  await list.getByRole("button", { name: /群創.*3481/ }).click();
  await expect(page.getByRole("heading", { name: "群創 3481" })).toBeVisible();
  await expect(list.getByRole("button", { name: /群創.*3481/ })).toHaveAttribute("aria-pressed", "true");
  await page.locator("summary").filter({ hasText: "進階篩選" }).click();
  await page.getByRole("combobox", { name: "篩選方向", exact: true }).selectOption("long");
  await expect(list.getByRole("button")).toHaveCount(1);
  await expect(page.getByRole("heading", { name: "台積電 2330" })).toBeVisible();
  expect(writes).toEqual([]);
});

for (const invalid of ["null", "{bad-json", JSON.stringify({ price_map: { payload: { stock_id: "9999", stock_name: "錯誤名稱" } } })]) {
  test(`missing or mismatched identity stays explicit: ${invalid}`, async ({ page }) => {
    const item = proposal(); item.proposal.evidence.items[0].snapshot_json = invalid;
    const errors: string[] = []; page.on("pageerror", error => errors.push(error.message));
    await mockResearch(page, [item]); await page.goto("/research");
    await expect(page.getByRole("heading", { name: "名稱未提供 2330" })).toBeVisible();
    await expect(page.getByText("錯誤名稱", { exact: true })).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

test("failed list read retains a visible error and reload action", async ({ page }) => {
  await mockResearch(page, [], true); await page.goto("/research");
  await expect(page.getByRole("region", { name: "研究候選", exact: true }).getByRole("alert")).toBeVisible();
  await expect(page.getByRole("button", { name: "重新讀取清單" })).toBeEnabled();
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toHaveCount(0);
});

for (const [width, theme] of [[390, "light"], [768, "dark"], [1440, "light"]] as const) {
  test(`${width}px ${theme}: readable without horizontal overflow`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 1000 });
    await page.addInitScript(color => localStorage.setItem("omi:settings:color", color), theme);
    await mockResearch(page); await page.goto("/research");
    await expect(page.getByRole("heading", { name: "台積電 2330" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`research-${width}-${theme}.png`), fullPage: true });
  });
}

for (const [market, locale, label] of [["us", "zh-TW", "股票研究候選"], ["tw", "en-US", "Stock research"], ["jp", "ja-JP", "株式リサーチ"], ["kr", "zh-TW", "股票研究候選"], ["crypto", "zh-TW", "股票研究候選"]]) {
  test(`${market}: sidebar research link remains available when market data fails`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 720 });
    await page.addInitScript(language => localStorage.setItem("omi:settings:language", language), locale);
    await mockResearch(page);
    await page.goto(`/?market=${market}`);
    const link = page.getByRole("link", { name: label, exact: true });
    await expect(link).toBeVisible();
    await expect(link).toBeInViewport();
    await expect(link).toHaveAttribute("href", "/research");
    await link.click();
    await expect(page.getByRole("heading", { name: "股票研究候選", exact: true })).toBeVisible();
  });
}

function usProposal() {
  const item = proposal("NVDA", "NVIDIA", -1);
  item.proposal.market = "US";
  item.currency = "USD"; item.promotion_supported = false;
  Object.assign(item.proposal.strategy, { shares: 1, entry_rule: "at_or_above", entry_price: 150.1234,
    stop_price: 155.12, targets: [{ price: 140, fraction: 0.5 }, { price: 130, fraction: 0.5 }],
    thesis: "美股日線反彈壓力研究（測試資料）", counter_evidence: ["測試失效界線：155.12"] });
  item.setup_evaluation = { status: "ready", gross_risk: "4.9966", net_stop_loss: null,
    target_scenarios: [{ gross_rr: "2.0260577", net_rr: null }, { gross_rr: "4.0274194", net_rr: null }],
    missing_costs: ["commission_rate", "short_borrow_per_share_session"] };
  item.proposal.evidence.items[0].source_ref = "research.us_watchlist_nomination.v1";
  item.proposal.evidence.items[0].snapshot_json = JSON.stringify({
    request: { nomination_origin: "OMI_SCREEN", horizon_sessions: 10 },
    identity: { market: "US", symbol: "NVDA", venue: "NASDAQ" }, discovery: { scope: "enabled_us_watchlist" },
  });
  return item;
}

test("market change resets pagination and selection; US stays USD and research only", async ({ page }, testInfo) => {
  const items = Array.from({ length: 21 }, (_, i) => proposal(String(2300 + i), `台股${i}`));
  const writes = await mockResearch(page, [...items, usProposal()]);
  await page.goto("/research");
  await page.getByRole("button", { name: "下一頁", exact: true }).click();
  await expect(page.getByText("第 2 頁", { exact: true })).toBeVisible();
  const request = page.waitForRequest(req => new URL(req.url()).searchParams.get("market") === "US"
    && new URL(req.url()).searchParams.get("offset") === "0");
  await page.getByRole("combobox", { name: "市場", exact: true }).selectOption("US");
  await request;
  await expect(page.getByRole("heading", { name: "NVDA", exact: true })).toBeVisible();
  await expect(page.getByText("第 1 頁", { exact: true })).toBeVisible();
  await expect(page.getByText("USD 美元", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "採用為條件候選", exact: true })).toBeDisabled();
  await expect(page.getByRole("link", { name: "開啟既有個股圖表" })).toHaveAttribute("href", "/?market=us&symbol=NVDA");
  expect(writes).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath("us-research-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("us-research-mobile.png"), fullPage: true });
  await page.getByRole("combobox", { name: "市場", exact: true }).selectOption("TW");
  await expect(page.getByRole("heading", { name: "台股0 2300" })).toBeVisible();
  await expect(page.getByRole("region", { name: "美股觀察名單掃描" })).toHaveCount(0);
});

test("opening US research reads scan status without starting a scan", async ({ page }) => {
  const requests: string[] = [];
  // StrictMode can abort the first mount. Count completed reads, and keep the
  // separate assertion below against every attempted write.
  page.on("requestfinished", request => { if (request.url().includes("us-watchlist-scan")) requests.push(request.url()); });
  const writes = await mockResearch(page, [usProposal()]);
  await page.goto("/research?market=US");
  await expect(page.getByRole("heading", { name: "NVDA", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "美股自選股 · 盤後自動" })).toBeVisible();
  await expect(page.getByText(/排程已啟用/)).toBeVisible();
  expect(requests).toHaveLength(1);
  expect(writes).toEqual([]);
});

test("old backend cannot show Taiwan proposals in the US list", async ({ page }) => {
  const writes = await mockResearch(page);
  await page.route(/\/(?:api|omi-data)\/research\/trade-proposals(?:\?|$)/, route => route.fulfill({
    json: { as_of: asOf, items: [proposal()], limit: 20, offset: 0, has_more: false },
  }));
  await page.goto("/research?market=US");
  await expect(page.getByText("目前 Backend 未提供按股彙整的候選清單", { exact: false })).toBeVisible();
  await expect(page.getByRole("heading", { name: "台積電 2330" })).toHaveCount(0);
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("cross-market deep link cannot render proposal details or start monitoring", async ({ page }) => {
  const writes = await mockResearch(page);
  const monitors: string[] = [];
  page.on("request", request => { if (request.url().includes("/monitor")) monitors.push(request.url()); });
  await page.goto("/research?market=US&proposal_id=test-2330");
  await expect(page.getByText("後端回傳的市場與目前選擇不符", { exact: false })).toBeVisible();
  await expect(page.getByRole("heading", { name: "台積電 2330" })).toHaveCount(0);
  expect(monitors).toEqual([]);
  expect(writes).toEqual([]);
});

test("pending US nomination cannot return into another market", async ({ page }) => {
  await mockResearch(page, []);
  let release: () => void = () => {};
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route(/\/(?:api|omi-data)\/research\/trade-proposals\/nominations$/, async route => {
    expect(route.request().postDataJSON().market).toBe("US");
    await pending;
    await route.fulfill({ status: 201, json: { status: "partial", nomination_origin: "USER_NOMINATION",
      coverage: { scope: "enabled_us_watchlist" }, scenarios: [] } });
  });
  await page.goto("/research?market=US");
  await page.locator("summary").filter({ hasText: "指定股票研究" }).click();
  await page.getByLabel("股票代號（1～5 檔）").fill("NVDA");
  await page.getByLabel("已完成日 K 截止日期").fill("2026-11-04");
  await page.getByRole("button", { name: "研究並保存", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "市場", exact: true })).toBeDisabled();
  release();
  await expect(page.getByRole("combobox", { name: "市場", exact: true })).toBeEnabled();
  await expect(page.getByRole("combobox", { name: "市場", exact: true })).toHaveValue("US");
});

for (const market of ["TW", "US"] as const) {
  test(`${market}: delete requires confirmation and stays removed after reload`, async ({ page }, testInfo) => {
    const items = [market === "US" ? usProposal() : proposal()];
    const saved = items[0].proposal;
    await mockResearch(page, items);
    let deletes = 0;
    await page.route(/\/(?:api|omi-data)\/research\/trade-proposals\/test-[^/?]+$/, async route => {
      if (route.request().method() !== "DELETE") return route.fallback();
      deletes++;
      expect(route.request().postDataJSON()).toEqual({ expected_revision_id: saved.revision_id });
      items.splice(0, 1);
      await route.fulfill({ json: { creation_id: saved.creation_id, revision_id: "deleted-revision", deleted_at: asOf, status: "deleted" } });
    });
    await page.goto(`/research?market=${market}`);
    await page.getByRole("button", { name: "刪除提案", exact: true }).click();
    const confirmation = page.getByRole("group", { name: "確認刪除提案" });
    await expect(confirmation).toBeVisible();
    await confirmation.getByRole("button", { name: "取消", exact: true }).click();
    expect(deletes).toBe(0);
    await page.getByRole("button", { name: "刪除提案", exact: true }).click();
    await page.screenshot({ path: testInfo.outputPath(`delete-${market}-desktop.png`), fullPage: true });
    await page.setViewportSize({ width: 390, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`delete-${market}-mobile.png`), fullPage: true });
    await confirmation.getByRole("button", { name: "確認刪除", exact: true }).click();
    await expect(page.getByText(/^沒有符合條件的已保存提案。/)).toBeVisible();
    await expect(page.getByRole("button", { name: "刪除提案", exact: true })).toHaveCount(0);
    await page.reload();
    await expect(page.getByText(/^沒有符合條件的已保存提案。/)).toBeVisible();
    expect(deletes).toBe(1);
  });
}

test("deleting the last item on a page returns to the previous page and freezes selection while pending", async ({ page }) => {
  const items = Array.from({ length: 21 }, (_, i) => proposal(String(2300 + i), `台股${i}`));
  const saved = items[20].proposal;
  await mockResearch(page, items);
  let release: () => void = () => {};
  let deletes = 0;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route(/\/(?:api|omi-data)\/research\/trade-proposals\/test-2320$/, async route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes++;
    await pending;
    items.splice(20, 1);
    await route.fulfill({ json: { creation_id: saved.creation_id, revision_id: "deleted-revision", deleted_at: asOf, status: "deleted" } });
  });
  await page.goto("/research");
  await page.getByRole("button", { name: "下一頁", exact: true }).click();
  await expect(page.getByRole("heading", { name: "台股20 2320", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "刪除提案", exact: true }).click();
  await page.getByRole("button", { name: "確認刪除", exact: true }).click();
  await expect(page.getByRole("button", { name: "刪除中…", exact: true })).toBeDisabled();
  await expect(page.getByRole("combobox", { name: "市場", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "上一頁", exact: true })).toBeDisabled();
  release();
  await expect(page.getByText("第 1 頁", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "台股0 2300", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "下一頁", exact: true })).toBeDisabled();
  expect(deletes).toBe(1);
});

for (const failure of ["conflict", "network"] as const) {
  test(`delete ${failure} preserves the proposal and does not retry automatically`, async ({ page }) => {
    await mockResearch(page, [proposal()]);
    let deletes = 0;
    await page.route(/\/(?:api|omi-data)\/research\/trade-proposals\/test-2330$/, async route => {
      if (route.request().method() !== "DELETE") return route.fallback();
      deletes++;
      if (failure === "network") return route.abort();
      return route.fulfill({ status: 409, json: { detail: { code: "REVISION_CONFLICT", message: "Reload before deleting." } } });
    });
    await page.goto("/research");
    await page.getByRole("button", { name: "刪除提案", exact: true }).click();
    await page.getByRole("button", { name: "確認刪除", exact: true }).click();
    await expect(page.getByRole("alert").filter({ hasText: "請重新讀取提案" })).toBeVisible();
    await expect(page.getByRole("button", { name: "確認刪除", exact: true })).toBeDisabled();
    await expect(page.getByRole("heading", { name: "台積電 2330", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "重新讀取提案", exact: true }).click();
    await expect(page.getByRole("button", { name: "刪除提案", exact: true })).toBeEnabled();
    expect(deletes).toBe(1);
  });
}

test("deleted revision read cannot fall back to a stale current proposal", async ({ page }) => {
  await mockResearch(page);
  await page.route(/\/(?:api|omi-data)\/research\/trade-proposals\/test-2330\/revisions$/, route => route.fulfill({
    status: 410, json: { detail: { code: "PROPOSAL_DELETED", message: "The research proposal was deleted." } },
  }));
  await page.goto("/research?proposal_id=test-2330");
  await expect(page.getByRole("alert").filter({ hasText: "此提案已刪除" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "台積電 2330", exact: true })).toHaveCount(0);
});


for (const fixed of [false, true]) test(`observation can open program analysis in ${fixed ? "fixed stocks" : "ordinary candidates"}`, async ({ page }) => {
  const base = proposal("2330", "台積電");
  const frozen: NominationSnapshot = {
    identity: { market: "TW", stock_id: "2330", stock_name: "台積電" },
    request: { nomination_origin: "OMI_SCREEN", strategy_profile: "observation" },
    assessment: { status: "observation_qualified", reason_codes: [] },
  };
  const observation: ProposalRead = { ...base, workflow_origin: "OMI_SCREEN", setup_evaluation: null, program_analysis_supported: true,
    proposal: { ...base.proposal, contract_version: "research.observation.v1", initial_risk_amount: null,
      strategy: { version: "tw.research.observation.v2", direction: 1, thesis: "整理突破研究", paper_eligibility: "ineligible", qualification_refs: [], screening: currentScreening.signals[0] as ScreeningSignal },
      evidence: { ...base.proposal.evidence, items: [{ ...base.proposal.evidence.items[0], snapshot_json: JSON.stringify(frozen) }] } } };
  const program = fixed ? proposal("2330", "台積電") : proposal("2317", "鴻海");
  program.proposal.creation_id = "program-target"; program.workflow_origin = "PROGRAM_NOMINATION";
  await mockResearch(page, [observation, program, proposal("1101","台泥")], false, ["2330", "2303"]);
  let started = false; let completed = false; let writes = 0;
  await page.route("**/program-analysis", route => {
    if (route.request().method() === "POST") { started = true; writes++; }
    return route.fulfill({ json: started ? completed ? { id: 73, status: "success", result: {
      status: "nominated", research_warnings: ["金額過大不宜作空"], reason_codes: [], proposal_refs: [{ creation_id: program.proposal.creation_id }],
    } } : { id: 73, status: "paused", result: { status: "partial", reason: "research_capacity" } } : null });
  });
  await page.goto("/research");
  const category = page.getByRole("combobox", { name: "策略／事件" });
  if (fixed) {
    await category.selectOption("fixed");
    const stocks = page.getByRole("list", { name: "已保存研究候選" });
    await expect(stocks.locator(":scope > li")).toHaveCount(2);
    await expect(stocks.getByRole("button", { name: /1101/ })).toHaveCount(0);
    await stocks.getByRole("button", { name: /2303/ }).click();
    await expect(page.getByRole("heading", { name: "2303" })).toBeVisible();
    await expect(page.getByText("尚無已保存的研究情境。").last()).toBeVisible();
    await stocks.getByRole("button", { name: /2330/ }).first().click();
    await page.getByRole("combobox", { name: "來源", exact: true }).selectOption("AI_NOMINATION");
    await expect(page.getByText("已有保存研究，目前的篩選條件沒有匹配情境。").last()).toBeVisible();
    await page.getByRole("combobox", { name: "來源", exact: true }).selectOption("OMI_SCREEN");
  }
  await expect(page.getByRole("combobox", { name: "來源", exact: true }).locator("option")).toHaveText([
    "全部來源", "人工提名", "AI 提名", "程式提名", "盤後自動",
  ]);
  await expect(page.getByRole("heading", { name: "台積電 2330" })).toBeVisible();
  await page.locator("summary", { hasText: "進出場分析結果" }).click();
  await expect(page.locator("dl[aria-label='已保存研究價位']")).toHaveCount(0);
  await page.getByRole("button", { name: "做詳細進出場分析", exact: true }).click();
  await expect(page.getByText("等待工作續行", { exact: true })).toBeVisible();
  completed = true;
  await page.getByRole("button", { name: "重新讀取分析狀態", exact: true }).click();
  await expect(page.getByText("已完成，列入程式提名", { exact: true })).toBeVisible();
  await expect(page.locator('section[aria-labelledby="detail-title"] > :first-child')).toHaveText("金額過大不宜作空");
  await page.getByRole("button", { name: "查看程式提名", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "來源", exact: true })).toHaveValue(fixed ? "OMI_SCREEN" : "PROGRAM_NOMINATION");
  await expect(category).toHaveValue(fixed ? "fixed" : "");
  await expect(page.getByRole("link", { name: "此提案連結" })).toHaveAttribute("href", /proposal_id=program-target$/);
  await expect(page.getByRole("heading", { name: fixed ? "台積電 2330" : "鴻海 2317" })).toBeVisible();
  if (fixed) {
    await page.getByRole("list", { name: "已保存研究候選" }).getByRole("button", { name: /台積電.*2330/ }).first().click();
    await expect(page.getByRole("link", { name: "此提案連結" })).toHaveAttribute("href", /proposal_id=program-target$/);
  }
  expect(writes).toBe(1);
});

for (const kind of ["observation", "program"] as const) {
  test(`${kind}: manual AI move keeps the candidate across reload`, async ({ page }) => {
    const base = proposal("2330", "台積電");
    const item: ProposalRead = kind === "program" ? { ...base, workflow_origin: "PROGRAM_NOMINATION" } : {
      ...base, workflow_origin: "OMI_SCREEN", setup_evaluation: null,
      proposal: { ...base.proposal, contract_version: "research.observation.v1", initial_risk_amount: null,
        strategy: { version: "tw.research.observation.v2", direction: 1, thesis: "觀察 fixture",
          paper_eligibility: "ineligible", qualification_refs: [], screening: currentScreening.signals[0] as ScreeningSignal } },
    };
    await mockResearch(page, [item]);
    await page.route("**/program-analysis", route => route.fulfill({ json: {
      id: 72, status: "success", result: { status: "rejected", reason_codes: ["NO_SETUP"] },
    } }));
    let moves = 0;
    await page.route("**/test-2330/move", route => {
      expect(route.request().postDataJSON()).toEqual({ expected_revision_id: "revision-2330", origin: "AI_NOMINATION" });
      moves++;
      item.workflow_origin = "AI_NOMINATION";
      item.proposal = { ...item.proposal, revision_id: "moved-revision", revision: 2 };
      return route.fulfill({ json: item });
    });
    await page.goto("/research");
    await page.getByRole("combobox", { name: "來源", exact: true }).selectOption(kind === "program" ? "PROGRAM_NOMINATION" : "OMI_SCREEN");
    if (kind === "observation") await page.getByText("觀察保存方式", { exact: true }).click();
    await expect(page.getByText(kind === "program"
      ? "程式提名完整保留兩個交易日，第三個交易日開盤自動移除；移至 AI 提名即可保留。"
      : "各日觀察保留當時證據。未形成交易方案時持續保留，可手動移除。", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "移至 AI 提名", exact: true }).click();
    await expect(page.getByText(/^沒有符合條件的已保存提案。/)).toBeVisible();
    await page.getByRole("combobox", { name: "來源", exact: true }).selectOption("AI_NOMINATION");
    await expect(page.getByRole("heading", { name: /台積電 2330/ })).toBeVisible();
    await expect(page.getByRole("button", { name: "移回盤後自動", exact: true })).toBeVisible();
    if (kind === "observation") {
      await page.getByText("觀察保存方式", { exact: true }).click();
      await expect(page.getByText("已移至 AI 提名，不受自動到期清理。", { exact: true })).toBeVisible();
    }
    await page.reload();
    await page.getByRole("combobox", { name: "來源", exact: true }).selectOption("AI_NOMINATION");
    await expect(page.getByRole("heading", { name: /台積電 2330/ })).toBeVisible();
    expect(moves).toBe(1);
  });
}


test("a cited revision remains inspectable after the current proposal changes", async ({ page }) => {
  const old = proposal();
  const current = { ...old, proposal: { ...old.proposal, revision: 2, revision_id: "current-v2" } };
  const writes = await mockResearch(page, [current]);
  const id = old.proposal.creation_id;
  await page.route(`**/${id}/revisions`, route => route.fulfill({
    json: { creation_id: id, as_of: asOf, revisions: [old, current] },
  }));
  await page.goto(`/research?market=TW&proposal_id=${id}&revision_id=${old.proposal.revision_id}`);
  const cited = page.getByRole("region", { name: "派報引用版本" });
  await expect(cited).toContainText("派報引用與目前版本不同");
  await expect(cited).toContainText("目前第 2 版");
  await cited.getByText("引用版本完整證據").click();
  await expect(cited.locator("pre")).toContainText(old.proposal.revision_id);
  expect(writes).toEqual([]);
});


for (const matches of [true, false]) test(`monitor error respects list revision match=${matches}`, async ({ page }) => {
  const base = proposal();
  const item: ProposalRead = { ...base, workflow_origin: "OMI_SCREEN", setup_evaluation: null,
    proposal: { ...base.proposal, contract_version: "research.observation.v1", initial_risk_amount: null,
      strategy: { version: "tw.research.observation.v2", direction: 1, thesis: "觀察", paper_eligibility: "ineligible",
        qualification_refs: [], screening: currentScreening.signals[0] as ScreeningSignal } } };
  const writes = await mockResearch(page, [item]);
  await page.route("**/trade-proposals?*", async route => {
    await route.fulfill({ json: { projection: stockGroupedProjection, evidence_included: false, execution_ready: false,
      as_of: asOf, limit: 20, offset: 0, has_more: false, items: [{ market: "TW", symbol: "2330", stock_name: "台積電",
        scenarios: [{ ...item.proposal, direction: "long", status: item.status, screening: item.proposal.strategy.screening,
          research_summary: { revision_id: matches ? item.proposal.revision_id : "other", checked_at: asOf,
            why: "清單測試證據", position: "待確認", quote: {}, next_condition: "核對收盤", limitations: [] } }] }] } });
  });
  await page.route("**/monitor", route => route.fulfill({ status: 503, json: { detail: "監看暫不可用" } }));
  await page.goto(`/research?market=TW&proposal_id=${item.proposal.creation_id}`);
  const panel = page.getByRole("region", { name: "研究進度" });
  await expect(panel.getByRole("alert")).toBeVisible();
  await expect(panel).toContainText(matches ? "同版本清單快照" : "尚無可讀的監看結果");
  await expect(panel.getByText(/清單測試證據/)).toHaveCount(matches ? 1 : 0);
  expect(writes).toEqual([]);
});

for (const slow of ["list", "current"] as const) test(`research progress does not wait for ${slow} or scheduled history`, async ({ page }) => {
  const base = proposal();
  const item: ProposalRead = { ...base, workflow_origin: "OMI_SCREEN", setup_evaluation: null,
    proposal: { ...base.proposal, contract_version: "research.observation.v1", initial_risk_amount: null,
      strategy: { version: "tw.research.observation.v2", direction: 1, thesis: "觀察", paper_eligibility: "ineligible",
        qualification_refs: [], screening: currentScreening.signals[0] as ScreeningSignal } } };
  const id = item.proposal.creation_id;
  const summary = { creation_id: id, revision_id: item.proposal.revision_id, checked_at: asOf, basis_date: "2026-12-03",
    why: "舊入選理由", position: "有效版定位", quote: {}, next_condition: "核對收盤", limitations: [],
    issues: [{ code: "map_pending", scope: "current", message: "現行阻礙" },
      { code: "original_map", scope: "provenance", message: "原圖沿革" }] };
  const writes = await mockResearch(page, [item]);
  let unblock!: () => void, history!: () => void, refresh!: () => void;
  const first = new Promise<void>(resolve => { unblock = resolve; });
  const revisions = new Promise<void>(resolve => { history = resolve; });
  const reload = new Promise<void>(resolve => { refresh = resolve; });
  let analysis = 0, refreshing = false;
  page.on("request", request => { if (request.url().includes("/program-analysis")) analysis++; });
  await page.route("**/trade-proposals?*", async route => {
    if (refreshing) await reload;
    else if (slow === "list") await first;
    await route.fulfill({ json: { projection: stockGroupedProjection, as_of: asOf, has_more: false,
      items: [{ market: "TW", symbol: "2330", stock_name: "台積電", scenarios: [{ ...item.proposal,
        direction: "long", status: item.status, screening: item.proposal.strategy.screening, research_summary: summary }] }] } });
  });
  await page.route(`**/trade-proposals/${id}`, async route => {
    if (slow === "current") await first;
    await route.fulfill({ json: item });
  });
  await page.route(`**/${id}/revisions`, async route => {
    await revisions;
    await route.fulfill({ json: { creation_id: id, revisions: [item, { ...item, status: "scheduled",
      proposal: { ...item.proposal, revision: 2, revision_id: "future" } }] } });
  });
  await page.route(`**/${id}/monitor`, route => route.fulfill({ json: { ...summary,
    research_summary: { ...summary, position: "有效版監看" } } }));
  await page.goto(`/research?market=TW&proposal_id=${id}`, { waitUntil: "domcontentloaded" });
  const panel = page.getByRole("region", { name: "研究進度" });
  await expect(panel).toContainText(slow === "list" ? "有效版監看" : "有效版定位");
  await expect(panel.getByText("現行阻礙")).toBeVisible();
  await expect(panel.getByText("原圖沿革")).not.toBeVisible();
  unblock();
  await expect(panel).toContainText("有效版監看");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toBeVisible();
  const done = page.waitForResponse(r => r.url().endsWith("/revisions"));
  history(); await done; refreshing = true;
  await page.getByRole("button", { name: "重新讀取清單" }).click();
  await expect(page.getByText(/更新中，保留上次清單/)).toBeVisible();
  await expect(panel).toContainText("有效版監看");
  refresh();
  await expect(page.getByText(/更新中，保留上次清單/)).toHaveCount(0);
  expect(analysis).toBe(0);
  expect(writes).toEqual([]);
});


test("same-query refresh advances the effective revision and never promotes a scheduled list head", async ({ page }) => {
  const base = proposal();
  const item: ProposalRead = { ...base, workflow_origin: "OMI_SCREEN", setup_evaluation: null,
    proposal: { ...base.proposal, contract_version: "research.observation.v1", initial_risk_amount: null,
      strategy: { version: "tw.research.observation.v2", direction: 1, thesis: "觀察", paper_eligibility: "ineligible",
        qualification_refs: [], screening: currentScreening.signals[0] as ScreeningSignal } } };
  const id = item.proposal.creation_id;
  const summary = { creation_id: id, revision_id: item.proposal.revision_id, checked_at: asOf, basis_date: "2026-12-03",
    why: "舊入選理由", position: "有效版定位", quote: {}, next_condition: "核對收盤", limitations: [],
    issues: [{ code: "map_pending", scope: "current", message: "現行阻礙" },
      { code: "original_map", scope: "provenance", message: "原圖沿革" }] };
  await mockResearch(page, [item]);
  let step = 0, analysis = 0;
  const effective = () => step < 2 ? item.proposal.revision_id : "effective-v2";
  await page.route("**/trade-proposals?*", route => {
    const revision_id = step === 3 ? "future" : effective();
    return route.fulfill({ json: { projection: stockGroupedProjection, items: [{ market: "TW", symbol: "2330",
      stock_name: "台積電", scenarios: [{ ...item.proposal, revision_id, direction: "long",
        status: step === 3 ? "scheduled" : "proposed", screening: item.proposal.strategy.screening,
        research_summary: { ...summary, revision_id, checked_at: "2030-01-01T10:00:00Z", position: "清單 " + revision_id } }] }] } });
  });
  await page.route(`**/trade-proposals/${id}`, route => route.fulfill({ json: { ...item,
    proposal: { ...item.proposal, revision_id: effective(), revision: step < 2 ? 1 : 2 } } }));
  await page.route(`**/${id}/program-analysis`, route => { analysis++; return route.fulfill({ json: null }); });
  await page.route(`**/${id}/monitor`, route => {
    const revision_id = step === 0 ? "mismatch" : effective();
    return route.fulfill({ json: { creation_id: id, revision_id,
      research_summary: { ...summary, revision_id, position: "監看 " + revision_id } } });
  });
  await page.goto("/research");
  const panel = page.getByRole("region", { name: "研究進度" });
  await page.getByText("進出場分析結果", { exact: true }).click();
  await expect.poll(() => analysis).toBeGreaterThan(0);
  const opened = analysis;
  await page.getByRole("button", { name: "重新讀取有效版" }).click();
  await expect(page.locator("details", { has: page.getByText("進出場分析結果", { exact: true }) })).not.toHaveAttribute("open", "");
  for (step = 1; step <= 3; step++) {
    const response = page.waitForResponse(r => r.url().endsWith("/monitor") && r.ok());
    await page.getByRole("button", { name: "重新讀取清單" }).click();
    await response;
    await expect(panel).toContainText((step === 3 ? "監看 " : "清單 ") + effective());
    await expect(panel).not.toContainText("future");
    expect(analysis).toBe(opened);
  }
});


test("late history and monitor from a different stock cannot replace the selected research", async ({ page }) => {
  const [a, b] = [proposal(), proposal("2303", "聯電")];
  const writes = await mockResearch(page, [a, b]);
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { release = resolve; });
  const started = page.waitForRequest(r => r.url().endsWith("/test-2330/monitor"));
  await page.route("**/test-2330/monitor", async route => {
    await waiting;
    await route.fulfill({ status: 503, json: { detail: "先前股票監看錯誤" } });
  });
  await page.route("**/test-2330/revisions", async route => {
    await waiting;
    await route.fulfill({ status: 410, json: { detail: "先前股票已刪除" } });
  });
  await page.goto("/research?market=TW&proposal_id=test-2330", { waitUntil: "domcontentloaded" });
  await started;
  await page.getByRole("list", { name: "已保存研究候選" }).getByRole("button", { name: /2303/ }).click();
  await expect(page.getByRole("heading", { name: /聯電 2303/ })).toBeVisible();
  release();
  await page.waitForLoadState("networkidle");
  await expect(page.getByRole("heading", { name: /聯電 2303/ })).toBeVisible();
  await expect(page.getByText(/先前股票/)).toHaveCount(0);
  expect(writes).toEqual([]);
});


test("a program nomination keeps dated research progress beside independent plan qualification", async ({ page }) => {
  const item = proposal("4571", "鈞興");
  item.workflow_origin = "PROGRAM_NOMINATION";
  const { creation_id, revision_id } = item.proposal;
  const writes = await mockResearch(page, [item]);
  await page.route(`**/${creation_id}/monitor`, route => route.fulfill({ json: {
    creation_id, revision_id, checked_at: asOf, status: "WAITING_PRICE", valid_from_date: "2026-11-06",
    valid_until_date: "2026-11-30", reason_codes: ["VALID_FROM_NOT_REACHED"], price_condition: "UNKNOWN",
    confirmation: "UNKNOWN", confirmation_basis: "completed_daily_f01", quote: {}, execution_ready: false,
    eligibility: null, limitations: [], research_summary: { creation_id, revision_id, checked_at: asOf,
      basis_date: "2026-11-04", position: "原觀察仍可定位", next_condition: "核對後續完成日",
      quote: { label: "13:30 延遲參考" }, limitations: [], issues: [] },
  } }));
  await page.goto("/research?market=TW&proposal_id=" + creation_id);
  const progress = page.getByRole("region", { name: "研究進度" });
  await expect(progress).toContainText("原觀察仍可定位");
  await expect(progress).toContainText("核對後續完成日");
  await expect(progress).toContainText("延遲參考");
  await expect(progress.locator('[title="WAITING_PRICE"]')).toHaveText("尚未到生效日");
  expect(writes).toEqual([]);
});
