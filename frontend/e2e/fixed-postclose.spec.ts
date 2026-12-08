import { expect, test } from "@playwright/test";

test("fixed TW research persists membership and opens a blocked day independently of nomination", async ({ page }) => {
  let roster = { revision: "a".repeat(64), stocks: [{ stock_id: "3711", enabled: true }, { stock_id: "2454", enabled: true }] };
  const writes: string[] = [];
  await page.route(/\/(?:api|omi-data)\//, async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/fixed-stocks")) {
      if (route.request().method() === "PUT") {
        const payload = route.request().postDataJSON();
        expect(payload.expected_revision).toBe(roster.revision);
        roster = { revision: "b".repeat(64), stocks: payload.stocks };
        writes.push(url.pathname);
      }
      return route.fulfill({ json: roster });
    }
    if (url.pathname.endsWith("/research/trade-proposals")) {
      const fixed = url.searchParams.get("watchlist") === "fixed";
      return route.fulfill({ json: { projection: "research.proposal_list.stock_grouped_summary.v1",
        watchlist: fixed ? "fixed" : null, as_of: "2026-11-20T17:00:00+08:00", has_more: false,
        items: fixed ? roster.stocks.filter(s => s.enabled).map(s => ({
          market: "TW", symbol: s.stock_id, stock_name: null, scenarios: [],
          empty_reason: s.stock_id === "3711" ? "data_blocked" : s.stock_id === "2454" ? "new_reason" : "no_saved_research",
        })) : [] } });
    }
    if (url.pathname.endsWith("/fixed-postclose")) {
      const row = { stock_id: "3711", stock_name: "日月光投控", basis: "2026-11-20", status: "DATA_BLOCKED",
        attempts: 1, reason_codes: ["SNAPSHOT_NOT_COMPUTED"], cutoff: "2026-11-20T16:00:00+08:00" };
      return route.fulfill({ json: { basis: row.basis, items: [{ ...row, ...(url.searchParams.has("stock_id") && {
        report: { observations: [], directions: { LEFT_LONG: { status: "NO_SETUP", signals: [], reason_codes: ["NO_MATCH"] } },
          price_map: { status: "missing" } } }) }], has_more: false, session_recorded: true,
          session: { enabled_stock_ids: ["3711"], status_counts: { DATA_BLOCKED: 1 } } } });
    }
    expect(route.request().method()).toBe("GET");
    return route.fulfill({ status: 503, json: { detail: "isolated fixture" } });
  });
  await page.goto("/research");
  const category = page.getByLabel("策略／事件");
  await category.selectOption("fixed");
  const stocks = page.getByRole("list", { name: "已保存研究候選" });
  await expect(stocks.getByRole("button", { name: /3711.*待補/ })).toBeVisible();
  await stocks.getByRole("button", { name: /2454/ }).click();
  await expect(page.getByRole("heading", { name: "2454" })).toBeVisible();
  await expect(page.getByText("目前沒有可顯示的研究情境，原因未提供。").last()).toBeVisible();
  const toggle = page.locator("summary").filter({ hasText: "自選股名單管理與盤後研究診斷" });
  const panel = page.locator("details").filter({ has: toggle }).first();
  await expect(panel.getByRole("button", { name: /查詢研究紀錄/ })).toBeHidden();
  await toggle.click();
  await expect(panel.getByText("交易日 2026-11-20", { exact: true })).toBeVisible();
  await panel.getByRole("button", { name: /日月光投控.*資料待補/ }).click();
  await expect(panel.getByText(/已嘗試 1 次/)).toBeVisible();
  await expect(panel.getByText(/NO_MATCH/)).toBeVisible();
  await panel.getByText(/管理固定名單/).click();
  await panel.getByRole("checkbox", { name: "3711" }).uncheck();
  await panel.getByRole("button", { name: "移除 2454" }).click();
  await panel.getByLabel("新增股票代號").fill("2330");
  await panel.getByRole("button", { name: "加入名單" }).click();
  await panel.getByRole("button", { name: "儲存名單" }).click();
  await expect(panel.getByText("固定名單已儲存並讀回。")).toBeVisible();
  await expect(stocks.getByRole("button", { name: /2330/ })).toBeVisible();
  await expect(stocks.getByRole("button", { name: /3711/ })).toHaveCount(0);
  await panel.getByRole("checkbox", { name: "2330" }).uncheck();
  await panel.getByRole("button", { name: "儲存名單" }).click();
  await expect(page.getByText(/目前沒有啟用的自選股/)).toBeVisible();
  await page.reload();
  await toggle.click();
  await panel.getByText(/管理固定名單/).click();
  await expect(panel.getByRole("checkbox", { name: "3711" })).not.toBeChecked();
  await expect(panel.getByRole("checkbox", { name: "2330" })).not.toBeChecked();
  expect(writes).toHaveLength(2);
});
