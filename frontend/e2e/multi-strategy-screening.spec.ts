import { expect, test } from "@playwright/test";
import type { ObservationProposal, ProposalRead, ScreeningSignal } from "../src/types/researchTrade";

const instant = "2026-11-13T10:00:00Z";
const api = "/api/research/trade-proposals";
// Deliberately small synthetic settings payload: UI consumes server fields,
// it does not carry a second inventory of production defaults.
const qualityDefaults = { version: 2, reversal_entry_mode: "structure_probe", volume_entry_mode: "breakout",
  range_entry_mode: "retest", after_first_target: "breakeven", trailing_atr: 2.5, time_exit_sessions: null,
  reversal_plan: { stop_buffer_atr: 1, minimum_target_atr: 1.5 },
  volume_plan: { stop_buffer_atr: 1, minimum_target_atr: 1.5 },
  range_plan: { stop_buffer_atr: 1, minimum_target_atr: 1.5 } };
const policy = { automatic_analysis: true, minimum_score: 50, daily_weight: 1, weekly_weight: 1,
  factors: { trend: 3, momentum: 2, rsi: 1, directional_strength: 1, money_flow: 1 }, screening: {
    minimum_turnover_twd: 5000000,
    reversal: { enabled: true, lookback: 20, minimum_move_pct: 10, minimum_deviation_atr: 1.5, structure_distance_atr: 1 },
    volume: { enabled: true, lookback: 20, minimum_rvol: 2, strong_close_fraction: 0.7 },
    range: { enabled: true, lookback: 20, minimum_touches: 2, touch_spacing: 3, edge_tolerance_atr: 0.5,
      minimum_width_atr: 2, maximum_width_atr: 12, breakout_margin_atr: 0.2, followup_sessions: 10, maximum_age_sessions: 60 },
    plan: { minimum_weighted_gross_rr: 1.5, stop_buffer_atr: 0.5, risk_budget_twd: 10000, lot_size: 1000,
      max_notional_twd: 1000000, holding_sessions: 20, entry_validity_sessions: 5 },
  } };

function observation(family: "volume" | "range", direction: 0 | 1): ProposalRead {
  const signal: ScreeningSignal = { policy: "tw.screening.three_families.v1", family, direction,
    settings_revision: "fixture-settings", event_id: `fixture-${family}`, state: direction ? "confirmed" : "triggered",
    label: direction ? "向上突破" : "爆量方向未明", basis_date: "2026-11-13", anchor_start: "2026-11-12", anchor_end: "2026-11-12",
    trigger_date: "2026-11-13", rank_value: 2, metrics: { rvol: 2, close_fraction: null },
    reason_codes: ["SYNTHETIC_SCREEN"], counter_evidence: ["測試反證"], plan_ready: direction === 1 };
  const proposal: ObservationProposal = { contract_version: "research.observation.v1", market: "TW", creation_id: family,
    revision_id: `revision-${family}`, revision: 1, supersedes: null, symbol: "2330", recorded_at: instant, effective_at: instant,
    change_reason: "fixture", evidence_hash: "fixture", initial_risk_amount: null, calendar_verified: false, planned_trade_dates: [],
    strategy: { version: "tw.research.observation.v2", direction, screening: signal, thesis: signal.label,
      paper_eligibility: "ineligible", qualification_refs: [] }, costs: { version: "fixture" }, evidence: {
      as_of_trade_date: signal.basis_date, cutoff: instant, price_basis: "analysis", items: [{ source_ref: "research.stock_nomination.v1",
        source_available_at: instant, received_at: instant, data_revision: "fixture", snapshot_json: JSON.stringify({
          identity: { market: "TW", stock_id: "2330", stock_name: "台積電" }, request: { nomination_origin: "OMI_SCREEN" }, screening: signal,
        }) }] } };
  return { proposal, status: "proposed", workflow_origin: "OMI_SCREEN", promotion_supported: false,
    setup_evaluation: null, eligibility: null, valid_from_date: null, valid_until_date: null };
}

for (const width of [1280, 390]) test(`three family controls, neutral evidence and server filters at ${width}px`, async ({ page }, testInfo) => {
  await page.setViewportSize({ width, height: 850 });
  let saved: typeof policy | null = null;
  const filters: string[] = [];
  const unexpectedWrites: string[] = [];
  const pageErrors: string[] = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  const items = [observation("volume", 0), observation("range", 1)];
  // Intercept every API operation; no settings/Journal writes reach a backend.
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const req = route.request(); const url = new URL(req.url());
    const path = url.pathname.replace(/^\/omi-data(?=\/)/, "/api");
    if (path === "/api/settings/observation-screening") {
      if (req.method() === "PUT") saved = req.postDataJSON();
      return route.fulfill({ json: { settings: saved ?? policy, revision: "fixture", quality_defaults: qualityDefaults } });
    }
    if (req.method() !== "GET") { unexpectedWrites.push(path); return route.fulfill({ status: 409, json: {} }); }
    if (path === api) {
      const family = url.searchParams.get("screening_family");
      const side = url.searchParams.get("direction");
      filters.push(url.search);
      const filtered = items.filter(item => (!family || item.proposal.strategy.screening?.family === family)
        && (!side || (item.proposal.strategy.direction === 0 ? "neutral" : "long") === side));
      return route.fulfill({ json: { projection: "research.proposal_list.summary.v1", evidence_included: false, execution_ready: false,
        as_of: instant, limit: 20, offset: 0, has_more: false, items: filtered.map(({ proposal: p }) => ({
          creation_id: p.creation_id, revision_id: p.revision_id, revision: 1, market: "TW", symbol: p.symbol, stock_name: "台積電",
          direction: p.strategy.direction === 0 ? "neutral" : "long", status: "proposed", workflow_origin: "OMI_SCREEN",
          as_of_trade_date: p.evidence.as_of_trade_date, cutoff: instant, recorded_at: instant, effective_at: instant,
          evidence_hash: "fixture", screening: p.strategy.screening, assessment_status: p.strategy.screening?.state, reason_codes: [],
        })) } });
    }
    if (path.endsWith("/program-analysis")) return route.fulfill({ json: { id: 1, status: "success",
      result: { status: "watching", reason_codes: ["SYNTHETIC_SCREEN"] } } });
    const item = items.find(item => path === `${api}/${item.proposal.creation_id}`);
    if (item) return route.fulfill({ json: item });
    if (path.endsWith("/revisions")) return route.fulfill({ json: { revisions: [] } });
    return route.fulfill({ status: 503, json: { detail: "Synthetic unavailable" } });
  });
  await page.goto("/research");
  await expect(page.getByRole("heading", { name: "台積電 2330 · 分類觀察" })).toBeVisible({ timeout: 15000 });
  await expect(page.getByText("保留觀察，等待進出場條件成立", { exact: true })).toBeVisible();
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("方向未明");
  await expect(page.getByText("技術分數", { exact: true })).toHaveCount(0);
  await page.getByRole("combobox", { name: "篩選種類", exact: true }).selectOption("range");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).not.toContainText("異常爆量");
  await page.getByRole("combobox", { name: "篩選種類", exact: true }).selectOption("volume");
  await page.getByRole("combobox", { name: "篩選方向", exact: true }).selectOption("neutral");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("異常爆量");
  await page.locator("summary").filter({ hasText: "三類篩選設定" }).click();
  await page.getByLabel("最低相對成交量（倍）", { exact: true }).fill("2.5");
  await page.getByLabel("啟用左側反轉", { exact: true }).uncheck();
  await page.getByLabel("啟用品質規則 v2", { exact: true }).check();
  await page.getByRole("combobox", { name: "爆量進場模式", exact: true }).selectOption("retest");
  await page.getByLabel("第一段後追蹤距離（ATR；留空停用）", { exact: true }).fill("");
  await page.getByRole("group", { name: "左側方案品質" }).getByLabel("第一目標距離下限（ATR）").fill("2");
  await page.getByRole("button", { name: "保存三類篩選設定", exact: true }).click();
  await expect(page.getByText("已保存。下一輪排程依新參數重新評估", { exact: false })).toBeVisible();
  expect(saved).toMatchObject({ screening: { volume: { minimum_rvol: 2.5 }, reversal: { enabled: false },
    quality: { volume_entry_mode: "retest", trailing_atr: null, reversal_plan: { minimum_target_atr: 2 } } } });
  expect(filters.some(value => value.includes("latest_events=true"))).toBe(true);
  await page.getByLabel("同一事件只顯示最新觀察").uncheck();
  await expect.poll(() => filters.some(value => value.includes("latest_events=false"))).toBe(true);
  expect(filters.some(value => value.includes("screening_family=volume") && value.includes("direction=neutral"))).toBe(true);
  expect(unexpectedWrites).toEqual([]);
  expect(pageErrors).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath(`screening-${width}.png`), fullPage: true });
});
