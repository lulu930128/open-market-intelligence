import { expect, test } from "@playwright/test";
import fixture from "./fixtures/consolidation.json";

type Policy = typeof fixture.settings;
const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value));
const nearLabel = "近觸發門檻（區間寬度比例）";
const saveLabel = "保存研究分類設定";

// The wire defaults intentionally differ from source starting values. The form
// must use this Backend response, never a second set of numeric defaults.
for (const width of [1440, 390]) for (const variant of ["omitted", "null", "empty", "partial", "full", "custom"] as const) {
  test(`settings ${variant} preparation preserves full policy at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    const errors: string[] = [];
    const writes: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    const raw = clone(fixture.settings);
    raw.automatic_analysis = false;
    raw.screening.plan.risk_budget_twd = 12345;
    raw.screening.plan.max_notional_twd = 765432;
    raw.screening.left_reversal.tail_probability = .1;
    raw.screening.consolidation.coil_width_ratio = .7;
    raw.screening.volume.minimum_rvol = 3;
    raw.screening.quality.volume_plan.minimum_first_target_rr = 1.7;
    const defaults = clone(fixture.settings.screening.directions);
    defaults.preparation.compression_ratio = .91;
    const preparation = variant === "custom" ? { ...raw.screening.directions.preparation,
      near_fraction: .3, minimum_breakout_rvol: 2.1, compression_ratio: .75 }
      : variant === "full" ? raw.screening.directions.preparation
      : { ...defaults.preparation, ...(variant === "partial" ? { near_fraction: .3 } : {}) };
    const directions = raw.screening.directions as Record<string, unknown>;
    if (variant === "omitted") delete directions.preparation;
    else directions.preparation = variant === "null" ? null : variant === "empty" ? {}
      : variant === "partial" ? { near_fraction: .3 } : preparation;
    const expected = { ...clone(raw), screening: { ...clone(raw.screening),
      directions: { ...clone(raw.screening.directions), preparation: { ...preparation, near_fraction: .35 } } } };
    let saved: Policy | undefined;
    await page.route(/\/(?:api|omi-data)\//, async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace(/^\/omi-data(?=\/)/, "/api");
      if (path === "/api/settings/observation-screening") {
        if (request.method() === "PUT") {
          saved = request.postDataJSON();
          // The PUT owner does not repeat the GET defaults envelope.
          return route.fulfill({ json: { settings: saved, revision: "edited" } });
        }
        return route.fulfill({ json: { settings: saved ?? raw, direction_defaults: defaults, revision: "fixture" } });
      }
      if (request.method() !== "GET") writes.push(path);
      if (path === "/api/research/trade-proposals") return route.fulfill({ json: {
        projection: "research.proposal_list.stock_grouped_summary.v1", items: [], has_more: false, limit: 20, offset: 0,
      } });
      return route.fulfill({ status: 503, json: { detail: "Isolated fixture" } });
    });
    await page.goto("/research");
    await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
    await expect(page.getByLabel(nearLabel, { exact: true })).toHaveValue(String(preparation.near_fraction));
    await expect(page.getByLabel("波幅收斂比例", { exact: true })).toHaveValue(String(preparation.compression_ratio));
    await page.getByLabel(nearLabel, { exact: true }).fill("0.35");
    await page.getByRole("button", { name: saveLabel, exact: true }).click();
    await expect.poll(() => saved).toEqual(expected);
    await expect(page.getByRole("status")).toContainText("已保存");
    await page.reload();
    await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
    await expect(page.getByLabel(nearLabel, { exact: true })).toHaveValue("0.35");
    await expect(page.getByLabel("波幅收斂比例", { exact: true })).toHaveValue(String(preparation.compression_ratio));
    await expect(page.getByLabel("每筆毛風險預算（TWD）", { exact: true })).toHaveValue("12345");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (variant === "null") await page.screenshot({ path: testInfo.outputPath(`settings-${width}.png`), fullPage: true });
    expect(errors).toEqual([]);
    expect(writes).toEqual([]);
  });
}

for (const missing of ["preparation_defaults", "trend_plan", "quality_plan", "left_reversal", "consolidation"] as const) {
  test(`incomplete ${missing} shows a settings error without a writable empty form`, async ({ page }) => {
    const raw = clone(fixture.settings);
    const errors: string[] = [];
    const writes: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    if (missing === "preparation_defaults") (raw.screening.directions as Record<string, unknown>).preparation = null;
    else if (missing === "trend_plan") (raw.screening.directions as Record<string, unknown>).trend_plan = null;
    else if (missing === "quality_plan") (raw.screening.quality as Record<string, unknown>).range_plan = null;
    else (raw.screening as Record<string, unknown>)[missing] = null;
    await page.route(/\/(?:api|omi-data)\//, async route => {
      if (route.request().method() !== "GET") writes.push(route.request().url());
      if (route.request().url().includes("/settings/observation-screening"))
        return route.fulfill({ json: { settings: raw } });
      return route.fulfill({ status: 503, json: { detail: "Isolated fixture" } });
    });
    await page.goto("/research");
    await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
    await expect(page.getByRole("alert").filter({ hasText: /研究設定不完整|Backend 未提供/ })).toBeVisible();
    await expect(page.getByRole("button", { name: saveLabel, exact: true })).toHaveCount(0);
    expect(errors).toEqual([]);
    expect(writes).toEqual([]);
  });
}
