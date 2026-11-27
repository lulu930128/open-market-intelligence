import { expect, test } from "@playwright/test";
import type { ObservationProposal, ProposalRead, ScreeningSignal } from "../src/types/researchTrade";
import { stockGroupedProjection, stockProposalGroups } from "./fixtures/stock-proposal-groups";

const instant = "2026-11-13T10:00:00Z";
const api = "/api/research/trade-proposals";
import fixture from "./fixtures/consolidation.json";
const policy = fixture.settings;
const qualityDefaults = policy.screening.quality;
const accumulationDefaults = { enabled: true, lookback: 20, maximum_width_pct: 18, minimum_preparation_signals: 2,
  contraction_ratio: 0.85, minimum_rvol: 1.8, minimum_change_pct: 2, minimum_body_atr: 0.8,
  strong_close_fraction: 0.65, breakout_margin_atr: 0.1, followup_sessions: 10, history_sessions: 400,
  minimum_similarity: 0.65, minimum_samples: 5, giveback_fraction: 0.5, risk_warning_rate: 0.5 };
const leftDefaults = { version: 1, atr_baseline: "prior", median_atr_sessions: 20, history_sessions: 252,
  minimum_samples: 60, tail_probability: .05, touch_tolerance_atr: .25, rebound_atr: .5, pressure_rvol: 1.5, maximum_followup_sessions: 40 };

function observation(family: "volume" | "range", direction: 0 | 1): ProposalRead {
  const signal: ScreeningSignal = { policy: "tw.screening.research_directions.v3", family, direction,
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
  let filterSupported = true;
  const filters: string[] = [];
  const unexpectedWrites: string[] = [];
  const pageErrors: string[] = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  const items = [observation("volume", 0), observation("range", 1)];
  const categories = [
    ["LEFT_LONG", "reversal", 1, "左側做多"], ["LEFT_SHORT", "reversal", -1, "左側做空"],
    ["RIGHT_LONG", "trend", 1, "右側做多"], ["RIGHT_SHORT", "trend", -1, "右側做空"],
    ["CONSOLIDATION_LONG", "range", 1, "整理帶量突破做多"], ["CONSOLIDATION_SHORT", "range", -1, "整理帶量突破做空"],
    ["CONSOLIDATION_UNDECIDED", "range", 0, "整理方向未定"],
  ] as const;
  for (const [category, family, direction, label] of categories) {
    const item = observation("volume", 0);
    const p = item.proposal as ObservationProposal;
    p.creation_id = category;
    p.strategy.direction = direction;
    p.strategy.screening = { ...p.strategy.screening!, policy: "tw.screening.research_directions.v3",
      family, direction, label, research_category: category, state: direction ? "triggered" : "watching", plan_ready: direction !== 0 };
    items.push(item);
  }
  for (const category of ["RIGHT_LONG", "RIGHT_SHORT"]) {
    const signal = items.find(item => item.proposal.creation_id === category)!.proposal.strategy.screening!;
    signal.state = "near_trigger"; signal.plan_ready = false; signal.trigger_date = null;
    signal.right_trend = { version: "tw.right_preparation.v1", phase: "NEAR_TRIGGER", proximity_status: "valid", proximity_fraction: 0.1667,
      upper: 104, lower: 98, trigger: 104.4, range_start: "2026-10-15", range_end: "2026-11-12", range_method: "prior_window",
      structure_labels: ["directional_trend", "confirmed_impulse", "compression"],
      conditions: { ma_alignment: "pass", swing_high_sequence: "unknown", dmi_direction: "pass", volume_confirmation: "fail" },
      measurements: { atr_prior: 2, atr_current: 2.5, rvol20: 1, clv: .6, ma20_distance_prior_atr: 1.8, ma60_distance_prior_atr: 3,
        pullback_to_impulse_volume: .7, pullback_to_prior20_volume: .8 },
      anchors: [], fibonacci: { status: "available", low: { kind: "low", pivot_date: "2026-10-15", confirmed_date: "2026-10-19", price: 98, scale: "owner_confirmed" },
        high: { kind: "high", pivot_date: "2026-11-02", confirmed_date: "2026-11-04", price: 104, scale: "owner_confirmed" },
        retracements: { "0.382": 101.708, "0.5": 101, "0.618": 100.292 }, extensions: { "1.272": 105.632, "1.618": 107.708 },
        aligned_zone_ids: {}, alignment_status: "unconfirmed", reason_codes: ["FIB_PRICE_MAP_ALIGNMENT_UNCONFIRMED"] },
      price_basis: "synthetic", basis_revision: "fixture", technical_revision: "fixture", invalidation_reasons: [],
      limitations: ["POST_CLOSE_PREPARATION_NOT_EXECUTABLE", "FIBONACCI_IS_PROJECTION_NOT_SUPPORT"] };
  }
  const leftSignal = items.find(item => item.proposal.creation_id === "LEFT_LONG")!.proposal.strategy.screening!;
  leftSignal.reversal_evidence = { version: "tw.left_reversal.v1", atr_current: 10, atr_prior: 2, atr_median: 1.9,
    atr_baseline: 2, atr_baseline_kind: "prior", atr_expansion_ratio: 5, atr_pct: 2,
    distributions: [{ sessions: 5, status: "available", current_return_pct: -5, sample_count: 100, sample_start: "2025-01-01", sample_end: "2026-11-06",
      mean_pct: 0, standard_deviation_pct: 1, percentile: .01, z_score: -5, lower_quantile_pct: -2, upper_quantile_pct: 2, reason_codes: [] }],
    conditions: { historical_tail: "pass", confirmed_swing: "pass" }, candle: { clv: .2, lower_wick_atr: 1 },
    benchmark: { move_pass: false, deviation_pass: true }, price_basis: "synthetic", basis_revision: "fixture", limitations: ["SYNTHETIC"],
    reaction: { status: "stalled", first_touch_date: "2026-11-06", completed_sessions: 5, mfe_atr: 0, latest_response_atr: 0,
      touch_count: 4, retest_count: 2, checkpoints: { "3": "stalled", "5": "stalled", "10": "pending" }, reason_codes: ["LEFT_REVIEW_5_SESSIONS_STALLED"], action: "review_only" } };
  leftSignal.price_research = { version: "tw.left_price_research.v1", status: "available", basis_revision: "fixture",
    reason_codes: ["LEFT_SECOND_STRUCTURE_UNKNOWN"], limitations: ["SYNTHETIC"], scenarios: [{ scenario_id: "S1", zone_id: "support-fixture", evidence_ids: ["confirmed-swing-fixture"],
      lower_bound: 94, upper_bound: 95, entry: 95, invalidation: 93.6, stop: 92, stop_buffer_atr: 1, risk_per_share: 3,
      targets: [96], target_zone_ids: ["target-fixture"], target_gross_rr: [.3333], theoretical_weighted_gross_rr: null,
      invalidated: false, qualification: "watching", suggested_shares: 0, gross_risk_twd: 0,
      reason_codes: ["SCREENING_RISK_BUDGET_TOO_SMALL", "SCREENING_TWO_STRUCTURAL_TARGETS_MISSING"], obstacles: [] }] };
  const launch = observation("volume", 1);
  const launchProposal = launch.proposal as ObservationProposal;
  launchProposal.creation_id = "accumulation";
  launchProposal.strategy.screening = { ...launchProposal.strategy.screening!, event_subtype: "accumulation_launch",
    event_id: "fixture-accumulation", label: "蓄勢後第一根放量拉升", state: "triggered", plan_ready: false,
    metrics: { preparation_score: 3, rvol: 2.4, phase: "launch_triggered" }, event_history: {
      version: "tw.accumulation.history.v1", status: "insufficient_samples", as_of: "2026-11-13", from_date: "2025-01-01",
      input_bar_count: 400, evaluated_count: 350, matching_count: 6, excluded_overlap_count: 3, excluded_input_count: 2,
      price_basis: "analysis", basis_revision: "fixture", technical_revision: "fixture",
      warnings: ["HISTORICAL_GIVEBACK_RISK_5D", "INSUFFICIENT_SAMPLES_CANNOT_INFER_PROBABILITY"],
      limitations: ["合成資料只驗證畫面，不代表正式自然產出。", "MFE/MAE 不推定日內先後。"],
      horizons: [1, 3, 5, 10, 20].map(sessions => ({ sessions, sample_count: sessions === 20 ? 3 : 5,
        immature_count: sessions === 20 ? 2 : 0, missing_count: 1, sufficient: sessions !== 20,
        mean_return_pct: -1.2, median_return_pct: -1, mean_mfe_pct: 3.1, mean_mae_pct: -4.5,
        breakout_sample_count: 3, below_breakout_rate: 2/3, below_launch_rate: 0.4, giveback_rate: 0.8 })),
      events: [{ event_date: "2025-03-05", similarity: 0.85, feature_distances: { rvol: 0.1 }, features: { rvol: 2.2 },
        outcomes: [{ sessions: 1, status: "complete", end_date: "2025-03-06", close_return_pct: -1,
          mfe_pct: 2, mae_pct: -3, below_breakout: true, below_launch: false, giveback: true }] }],
    } };
  items.push(launch);
  // Intercept every API operation; no settings/Journal writes reach a backend.
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const req = route.request(); const url = new URL(req.url());
    const path = url.pathname.replace(/^\/omi-data(?=\/)/, "/api");
    if (path === "/api/settings/observation-screening") {
      if (req.method() === "PUT") saved = req.postDataJSON();
      return route.fulfill({ json: { settings: saved ?? policy, revision: "fixture", quality_defaults: qualityDefaults, accumulation_defaults: accumulationDefaults, left_reversal_defaults: leftDefaults,
        direction_defaults: { version: 3, trend_enabled: true, trend_plan: { stop_buffer_atr: 1 }, preparation: { near_fraction: .2, minimum_range_atr: .5, minimum_breakout_rvol: 1.3, strong_close_fraction: .6, compression_ratio: .85 } } } });
    }
    if (req.method() !== "GET") { unexpectedWrites.push(path); return route.fulfill({ status: 409, json: {} }); }
    if (path === api) {
      const family = url.searchParams.get("screening_family");
      const side = url.searchParams.get("direction");
      const category = url.searchParams.get("research_category");
      const subtype = url.searchParams.get("event_subtype");
      filters.push(url.search);
      const filtered = items.filter(item => (!family || item.proposal.strategy.screening?.family === family)
        && (!side || (item.proposal.strategy.direction === 0 ? "neutral" : item.proposal.strategy.direction === 1 ? "long" : "short") === side)
        && (!category || item.proposal.strategy.screening?.research_category === category)
        && (!subtype || (subtype === "volume_anomaly" ? item.proposal.strategy.screening?.family === "volume" && !item.proposal.strategy.screening?.event_subtype
          : item.proposal.strategy.screening?.event_subtype === subtype)));
      return route.fulfill({ json: { projection: stockGroupedProjection, right_preparation_supported: true, evidence_included: false, execution_ready: false, ...(filterSupported ? { event_subtype_filter_supported: true } : {}),
        as_of: instant, limit: 20, offset: 0, has_more: false, items: stockProposalGroups(filtered.map(({ proposal: p }) => ({
          creation_id: p.creation_id, revision_id: p.revision_id, revision: 1, market: "TW", symbol: p.symbol, stock_name: "台積電",
          direction: p.strategy.direction === 0 ? "neutral" : p.strategy.direction === 1 ? "long" : "short", status: "proposed", workflow_origin: "OMI_SCREEN",
          as_of_trade_date: p.evidence.as_of_trade_date, cutoff: instant, recorded_at: instant, effective_at: instant,
          evidence_hash: "fixture", screening: p.strategy.screening, assessment_status: p.strategy.screening?.state, reason_codes: [],
        }))) } });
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
  for (const [category, , , label] of categories) {
    await page.getByRole("combobox", { name: "策略／事件", exact: true }).selectOption(category);
    await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText(label);
    await expect(page.getByRole("list", { name: "已保存研究候選" }).getByRole("button")).toHaveCount(1);
    if (category === "LEFT_LONG") {
      await expect(page.getByRole("region", { name: "左側自適應波動證據" })).toContainText("同期間標準差");
      await expect(page.getByRole("region", { name: "純價格結構研究" })).toContainText("SCREENING_RISK_BUDGET_TOO_SMALL");
      await expect(page.getByRole("region", { name: "左側結構反應追蹤" })).toContainText("5 日：反彈不足／停滯");
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.getByRole("region", { name: "純價格結構研究" }).screenshot({ path: testInfo.outputPath(`left-price-${width}.png`) });
    }
    if (category.startsWith("RIGHT_")) {
      const right = page.getByRole("region", { name: "右側盤後預備研究" });
      await expect(right).toContainText("接近觸發");
      await expect(right).toContainText("RVOL20（不含今日）");
      await expect(right).toContainText("101.708");
      await expect(right).toContainText("不能單獨產生正式停損");
      await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("區間距離 0.167");
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await right.screenshot({ path: testInfo.outputPath(`right-${category}-${width}.png`) });
    }
  }
  await expect(page.getByText("整理已成立，等待有效量價突破；這是觀察類別，沒有多空交易方案。")).toBeVisible();
  await page.getByRole("combobox", { name: "策略／事件", exact: true }).selectOption("range");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).not.toContainText("異常爆量");
  await page.getByRole("combobox", { name: "策略／事件", exact: true }).selectOption("volume");
  await page.locator("summary").filter({ hasText: "進階篩選" }).click();
  await page.getByRole("combobox", { name: "篩選方向", exact: true }).selectOption("neutral");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("異常爆量");
  await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
  await page.getByLabel("最低相對成交量（倍）", { exact: true }).fill("2.5");
  await page.getByLabel("啟用左側反轉", { exact: true }).uncheck();
  await expect(page.getByLabel("啟用品質規則 v2", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("啟用七向研究分類", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("合格分數（1～100）", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("option", { name: "Daily", exact: true })).toHaveCount(0);
  await page.getByLabel("近觸發門檻（區間寬度比例）", { exact: true }).fill("0.3");
  await expect(page.getByRole("checkbox", { name: "啟用個股歷史分位研究", exact: true })).toHaveCount(0);
  await page.getByRole("combobox", { name: "波動基準", exact: true }).selectOption("median");
  await page.getByRole("combobox", { name: "爆量進場模式", exact: true }).selectOption("retest");
  await page.getByLabel("第一段後追蹤距離（ATR；留空停用）", { exact: true }).fill("");
  await page.getByRole("group", { name: "左側方案品質" }).getByLabel("第一目標距離下限（ATR）").fill("2");
  await page.getByRole("button", { name: "保存研究分類設定", exact: true }).click();
  await expect(page.getByText("已保存。下一輪排程依新參數重新評估", { exact: false })).toBeVisible();
  expect(saved).toMatchObject({ screening: { volume: { minimum_rvol: 2.5 }, reversal: { enabled: false },
    directions: { preparation: { near_fraction: .3 } },
    quality: { volume_entry_mode: "retest", trailing_atr: null, reversal_plan: { minimum_target_atr: 2 } } } });
  expect(filters.some(value => value.includes("latest_events=true"))).toBe(true);
  await page.getByLabel("同一事件只顯示最新觀察").uncheck();
  await expect.poll(() => filters.some(value => value.includes("latest_events=false"))).toBe(true);
  expect(filters.some(value => value.includes("screening_family=volume") && value.includes("direction=neutral"))).toBe(true);
  await page.getByRole("combobox", { name: "策略／事件", exact: true }).selectOption("accumulation_launch");
  await expect(page.getByRole("list", { name: "已保存研究候選" }).getByRole("button")).toHaveCount(1);
  await expect(page.getByText("歷史回吐風險", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "同股歷史相似事件" })).toContainText("歷史比較不影響候選保留");
  await expect(page.getByRole("region", { name: "20 日歷史統計", exact: true })).toContainText("有效 3；未成熟 2；缺資料 1");
  await page.getByText("代表日期與逐事件檢算（1 筆）").click();
  await page.getByText("2025-03-05 · 相似度 85.0%").click();
  await expect(page.getByText(/截至 2025-03-06；收盤/)).toBeVisible();
  await page.getByRole("checkbox", { name: "啟用蓄勢後放量啟動", exact: true }).check();
  await page.getByRole("spinbutton", { name: "拉升最低量比", exact: true }).fill("2.4");
  await page.getByRole("button", { name: "保存研究分類設定", exact: true }).click();
  await expect.poll(() => (saved?.screening as typeof policy.screening & { accumulation?: { minimum_rvol: number } })?.accumulation?.minimum_rvol).toBe(2.4);
  expect(filters.some(value => value.includes("event_subtype=accumulation_launch"))).toBe(true);
  expect(unexpectedWrites).toEqual([]);
  expect(pageErrors).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
  await page.getByRole("region", { name: "同股歷史相似事件" }).screenshot({ path: testInfo.outputPath(`accumulation-history-${width}.png`) });
  await page.screenshot({ path: testInfo.outputPath(`screening-${width}.png`), fullPage: true });
  filterSupported = false;
  await page.reload();
  await expect(page.getByRole("combobox", { name: "策略／事件", exact: true }).locator('option[value="accumulation_launch"]')).toHaveJSProperty("disabled", true);
  await expect(page.getByRole("combobox", { name: "策略／事件", exact: true })).toBeEnabled();
  await expect(page.getByText("特殊事件篩選目前不可用。", { exact: true })).toBeVisible();
});
