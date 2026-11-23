import { expect, test, type Page } from "@playwright/test";
import fixture from "./fixtures/consolidation.json";
import { stockGroupedProjection, stockProposalGroups } from "./fixtures/stock-proposal-groups";

const api = "/api/research/trade-proposals";
const categoryKeys = ["screening_family", "research_category", "event_subtype"];
const choices = [
  ["reversal", "全部左側", "screening_family"], ["LEFT_LONG", "左側做多", "research_category"],
  ["LEFT_SHORT", "左側做空", "research_category"], ["trend", "全部右側", "screening_family"],
  ["RIGHT_LONG", "右側做多", "research_category"], ["RIGHT_SHORT", "右側做空", "research_category"],
  ["range", "全部整理", "screening_family"], ["CONSOLIDATION_LONG", "整理做多", "research_category"],
  ["CONSOLIDATION_SHORT", "整理做空", "research_category"], ["CONSOLIDATION_UNDECIDED", "整理方向未定", "research_category"],
  ["volume", "全部量價事件", "screening_family"], ["volume_anomaly", "異常爆量", "event_subtype"],
  ["accumulation_launch", "蓄勢後放量啟動", "event_subtype"], ["", "全部候選", ""],
] as const;

async function mockCandidates(page: Page, supported: boolean | undefined) {
  const state = { supported, queries: [] as URLSearchParams[], detailIds: [] as string[], writes: [] as string[],
    errors: [] as string[], pause: null as null | { value: string; release: Promise<void> } };
  page.on("pageerror", error => state.errors.push(error.message));
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const req = route.request(), url = new URL(req.url());
    const path = url.pathname.replace(/^\/omi-data(?=\/)/, "/api");
    if (req.method() !== "GET") { state.writes.push(path); return route.fulfill({ status: 409, json: {} }); }
    if (path === "/api/settings/observation-screening") return route.fulfill({ json: url.searchParams.get("market") === "US"
      ? { settings: { automatic_analysis: true, minimum_score: 50, daily_weight: 1, weekly_weight: 1, factors: { trend: 1 } } }
      : { settings: { ...fixture.settings, screening: { ...fixture.settings.screening,
        directions: { ...fixture.settings.screening.directions, preparation: null } } },
        direction_defaults: fixture.settings.screening.directions } });
    if (path === api) {
      state.queries.push(url.searchParams);
      const value = categoryKeys.map(key => url.searchParams.get(key)).find(Boolean) ?? "all";
      if (state.pause?.value === value) await state.pause.release;
      const market = url.searchParams.get("market")!, offset = Number(url.searchParams.get("offset"));
      return route.fulfill({ json: { projection: stockGroupedProjection, as_of: "2026-11-17T12:00:00Z",
        limit: 20, offset, has_more: offset === 0,
        ...(state.supported === undefined ? {} : { event_subtype_filter_supported: state.supported }),
        items: stockProposalGroups([0, 1].map(index => ({ creation_id: `${market}-${value}-${offset}-${index}`, revision_id: `rev-${index}`,
          revision: 1, market, symbol: market === "TW" ? String(2330 + index) : ["AAPL", "MSFT"][index],
          stock_name: `候選 ${value} ${offset + index}`, direction: "neutral", status: "proposed", workflow_origin: "OMI_SCREEN",
          as_of_trade_date: "2026-11-17", recorded_at: "2026-11-17T12:00:00Z", reason_codes: [] }))) } });
    }
    if (path.endsWith("/revisions")) return route.fulfill({ json: { revisions: [] } });
    if (path.startsWith(`${api}/`)) state.detailIds.push(path.slice(api.length + 1));
    return route.fulfill({ status: 503, json: { detail: "Isolated detail unavailable" } });
  });
  return state;
}

for (const width of [1440, 390]) test(`strategy groups and seven directions map to one filter at ${width}px`, async ({ page }, testInfo) => {
  await page.setViewportSize({ width, height: 900 });
  const state = await mockCandidates(page, true);
  await page.goto("/research");
  const panel = page.getByRole("region", { name: "已保存候選", exact: true });
  const selector = panel.getByRole("combobox", { name: "策略／事件", exact: true });
  const list = page.getByRole("list", { name: "已保存研究候選" });
  await expect(list.getByRole("button")).toHaveCount(2);
  await expect(selector).toHaveValue("");
  await expect(panel.getByRole("combobox")).toHaveCount(3);
  await expect(page.getByRole("combobox", { name: "篩選方向", exact: true })).toBeHidden();
  expect(await selector.locator("optgroup").evaluateAll(nodes => nodes.map(node => node.getAttribute("label"))))
    .toEqual(["左側交易", "右側交易", "整理／收斂", "特殊量價事件"]);
  await expect(selector.locator("option")).toHaveCount(14);
  await expect(page.getByRole("combobox", { name: "篩選種類", exact: true })).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "研究分類", exact: true })).toHaveCount(0);
  for (const [value, label, queryKey] of choices) {
    await selector.selectOption({ label });
    await expect(list).toContainText(`候選 ${value || "all"} 0`);
    const query = state.queries.at(-1)!;
    expect(categoryKeys.filter(key => query.has(key))).toEqual(queryKey ? [queryKey] : []);
    if (queryKey) expect(query.get(queryKey)).toBe(value);
    expect(query.has("direction")).toBe(false);
    expect(query.get("latest_events")).toBe("true");
    expect(query.get("offset")).toBe("0");
  }
  // Native controls remain keyboard-operable, including the collapsed direction.
  await selector.focus(); await page.keyboard.press("Home"); await page.keyboard.press("ArrowDown"); await page.keyboard.press("Tab");
  await expect(selector).toHaveValue("reversal");
  await expect(list).toContainText("候選 reversal 0");
  const advanced = panel.locator("summary");
  await advanced.focus(); await page.keyboard.press("Enter");
  await expect(page.getByRole("combobox", { name: "篩選方向", exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await panel.screenshot({ path: testInfo.outputPath(`candidate-filters-${width}.png`) });
  // The existing null-preparation fix continues to work in the same page.
  await page.locator("summary").filter({ hasText: "研究分類設定" }).click();
  await expect(page.getByRole("spinbutton", { name: "近觸發門檻（區間寬度比例）", exact: true })).toHaveValue("0.2");
  expect(state.errors).toEqual([]); expect(state.writes).toEqual([]);
});

test("selection, loading, pagination, direction, source, market and latest filters stay coherent", async ({ page }) => {
  const state = await mockCandidates(page, true);
  await page.goto("/research");
  const panel = page.getByRole("region", { name: "已保存候選", exact: true });
  const selector = panel.getByRole("combobox", { name: "策略／事件", exact: true });
  const list = page.getByRole("list", { name: "已保存研究候選" });
  await expect(list.getByRole("button")).toHaveCount(2);
  await list.getByRole("button").nth(1).click();
  await expect(list.getByRole("button").nth(1)).toHaveAttribute("aria-pressed", "true");
  await panel.getByRole("button", { name: "下一頁" }).click();
  await expect(panel).toContainText("第 2 頁");
  expect(state.queries.at(-1)!.get("offset")).toBe("20");
  let release!: () => void;
  state.pause = { value: "range", release: new Promise<void>(resolve => { release = resolve; }) };
  await selector.selectOption("range");
  await expect(panel.getByRole("status")).toHaveText("讀取候選中…");
  await expect(list).toHaveCount(0);
  await expect(page.getByText("選取已保存提案，查看價位、證據、歷史與監控。")).toBeVisible();
  release(); state.pause = null;
  await expect(list).toContainText("候選 range 0");
  await expect(list.getByRole("button").first()).toHaveAttribute("aria-pressed", "true");
  await panel.locator("summary").click();
  const side = page.getByRole("combobox", { name: "篩選方向", exact: true });
  await side.selectOption("short");
  await expect.poll(() => state.queries.at(-1)!.get("direction")).toBe("short");
  await selector.selectOption("LEFT_LONG");
  await expect(side).toHaveValue("long"); await expect(side).toBeDisabled();
  await expect(list).toContainText("候選 LEFT_LONG 0");
  expect(state.queries.at(-1)!.has("direction")).toBe(false);
  await selector.selectOption("trend");
  await expect(side).toHaveValue(""); await expect(side).toBeEnabled();
  await side.selectOption("neutral");
  await expect(list).toContainText("候選 trend 0");
  await panel.getByRole("button", { name: "下一頁" }).click();
  await expect(panel).toContainText("第 2 頁");
  await panel.getByRole("combobox", { name: "來源", exact: true }).selectOption("AI_NOMINATION");
  await expect(panel).toContainText("第 1 頁");
  expect(Object.fromEntries(state.queries.at(-1)!)).toMatchObject({ origin: "AI_NOMINATION", direction: "neutral", screening_family: "trend", offset: "0" });
  await page.getByLabel("同一事件只顯示最新觀察").uncheck();
  await expect.poll(() => state.queries.at(-1)!.get("latest_events")).toBe("false");
  await selector.selectOption("accumulation_launch");
  await expect(list).toContainText("候選 accumulation_launch 0");
  await panel.getByRole("combobox", { name: "市場", exact: true }).selectOption("US");
  await expect(selector).toHaveCount(0);
  await expect(list).toContainText("AAPL");
  expect(Object.fromEntries(state.queries.at(-1)!)).toMatchObject({ market: "US", origin: "AI_NOMINATION", latest_events: "false", offset: "0" });
  expect(categoryKeys.some(key => state.queries.at(-1)!.has(key))).toBe(false);
  await side.selectOption("long");
  await expect.poll(() => state.queries.at(-1)!.get("direction")).toBe("long");
  await panel.getByRole("combobox", { name: "市場", exact: true }).selectOption("TW");
  await expect(selector).toHaveValue("accumulation_launch");
  await expect(list).toContainText("候選 accumulation_launch 0");
  expect(Object.fromEntries(state.queries.at(-1)!)).toMatchObject({ market: "TW", event_subtype: "accumulation_launch", direction: "long", latest_events: "false" });
  expect(state.errors).toEqual([]); expect(state.writes).toEqual([]);
});

for (const supported of [false, undefined]) test(`unsupported event capability ${supported} never displays unfiltered results`, async ({ page }) => {
  const state = await mockCandidates(page, supported);
  await page.goto("/research");
  const selector = page.getByRole("combobox", { name: "策略／事件", exact: true });
  await expect(page.getByText("特殊事件篩選目前不可用。", { exact: true })).toBeVisible();
  await expect(selector).toBeEnabled();
  for (const value of ["volume_anomaly", "accumulation_launch"]) await expect(selector.locator(`option[value="${value}"]`)).toHaveJSProperty("disabled", true);
  await selector.selectOption("volume");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("候選 volume 0");
  state.supported = true;
  await page.getByRole("button", { name: "重新讀取清單" }).click();
  await expect(selector.locator('option[value="volume_anomaly"]')).toHaveJSProperty("disabled", false);
  state.supported = supported;
  const count = state.queries.length;
  await selector.selectOption("volume_anomaly");
  await expect(page.getByRole("alert").filter({ hasText: "已停止顯示結果" })).toBeVisible();
  await expect(selector).toHaveValue("volume_anomaly");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toHaveCount(0);
  expect(state.queries.length).toBe(count + 1);
  expect(state.queries.at(-1)!.get("event_subtype")).toBe("volume_anomaly");
  await selector.selectOption("");
  await expect(page.getByRole("list", { name: "已保存研究候選" })).toContainText("候選 all 0");
  expect(state.errors).toEqual([]); expect(state.writes).toEqual([]);
});
