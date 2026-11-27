import { expect, test } from "@playwright/test";
import fixture from "./fixtures/consolidation.json";
import { stockGroupedProjection, stockProposalGroups } from "./fixtures/stock-proposal-groups";

// Generated from the Backend synthetic detector and PriceResearch contract.
// Every API route is intercepted; no settings/Journal/runtime writes are made.
for (const width of [1440, 390]) test(`consolidation evidence and independent plans at ${width}px`, async ({ page }, testInfo) => {
  await page.setViewportSize({ width, height: 900 });
  const errors: string[] = [];
  const writes: string[] = [];
  let saved: typeof fixture.settings | null = null;
  page.on("pageerror", error => errors.push(error.message));
  const instant = "2026-10-02T12:00:00Z";
  const items = fixture.signals.map((signal, index) => ({
    proposal: { contract_version: "research.observation.v1", market: "TW", creation_id: `consolidation-${index}`,
      revision_id: `revision-${index}`, revision: 1, symbol: "TEST", stock_name: "整理測試", status: "proposed",
      recorded_at: instant, effective_at: instant, evidence_hash: "synthetic", evidence: { market: "TW", as_of_trade_date: signal.basis_date,
        cutoff: instant, price_basis: "analysis", items: [] }, strategy: { version: "tw.research.observation.v2",
        direction: signal.direction, thesis: signal.label, screening: signal }, planned_trade_dates: [], audit: {} },
    workflow_origin: "OMI_SCREEN", research_only: true, promotion_supported: false, status: "available",
    eligibility: null, calculation: null,
  }));
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/omi-data(?=\/)/, "/api");
    if (path === "/api/settings/observation-screening") {
      if (request.method() === "PUT") saved = request.postDataJSON();
      return route.fulfill({ json: { settings: saved ?? fixture.settings, revision: "fixture",
        consolidation_defaults: fixture.consolidation_defaults, quality_defaults: fixture.settings.screening.quality,
        direction_defaults: fixture.settings.screening.directions } });
    }
    if (request.method() !== "GET") { writes.push(path); return route.fulfill({ status: 409, json: {} }); }
    if (path === "/api/research/trade-proposals") return route.fulfill({ json: {
      projection: stockGroupedProjection, right_preparation_supported: true, evidence_included: false,
      execution_ready: false, as_of: instant, limit: 20, offset: 0, has_more: false,
      items: stockProposalGroups(items.map(({ proposal: p }) => ({ ...p, direction: p.strategy.direction === 0 ? "neutral" : "long",
        workflow_origin: "OMI_SCREEN", as_of_trade_date: p.evidence.as_of_trade_date, cutoff: instant,
        screening: p.strategy.screening, assessment_status: p.strategy.screening.state, reason_codes: [] }))) } });
    if (path.endsWith("/revisions")) return route.fulfill({ json: { revisions: [] } });
    if (path.endsWith("/program-analysis")) return route.fulfill({ json: null });
    const item = items.find(item => path.endsWith("/"+item.proposal.creation_id));
    if (item) return route.fulfill({ json: item });
    return route.fulfill({ status: 503, json: { detail: "Synthetic unavailable" } });
  });
  await page.goto("/research");
  const list = page.getByRole("list", { name: "已保存研究候選" });
  await expect(list).toContainText("BOX");
  await expect(list).toContainText("突破嘗試（尚未確認）");
  await expect(list).toContainText("假突破／收盤回區間");
  await expect(page.getByRole("region", { name: "整理結構證據" })).toContainText("量價突破已確認");
  const price = page.getByRole("region", { name: "純價格結構研究" });
  await expect(price).toContainText("S1 · 突破");
  await expect(price).toContainText("S1 · 回測");
  await expect(price).toContainText("SCREENING_SIGNAL_NOT_PLAN_READY");
  await page.getByText("可檢算的品質證據", { exact: true }).click();
  await expect(page.getByText("後半／前半均量", { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath(`consolidation-${width}.png`), fullPage: true });
  await list.getByRole("list", { name: "TEST 研究情境" }).getByRole("button", { name: /突破嘗試（尚未確認）/ }).click();
  await expect(page.getByRole("region", { name: "整理結構證據" })).toContainText("僅供觀察");
  await expect(page.getByRole("region", { name: "純價格結構研究" })).toHaveCount(0);
  await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
  await page.getByLabel("CONTRACTION 後半／前半均量上限", { exact: true }).fill("0.8");
  await page.getByRole("button", { name: "保存研究分類設定", exact: true }).click();
  await expect.poll(() => saved?.screening.consolidation.contraction_volume_ratio).toBe(.8);
  expect(writes).toEqual([]); expect(errors).toEqual([]);
});
