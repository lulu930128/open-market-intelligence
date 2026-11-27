import { expect, test } from "@playwright/test";

test("fixed TW research persists membership and opens a blocked day independently of nomination", async ({ page }) => {
  let roster = { revision: "a".repeat(64), stocks: [{ stock_id: "3711", enabled: true }] };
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
  const panel = page.getByRole("region", { name: "盤後固定研究股" });
  await expect(panel.getByText(/交易日 2026-11-20.*啟用 1 檔.*資料待補 1/)).toBeVisible();
  await panel.getByRole("button", { name: /日月光投控.*資料待補/ }).click();
  await expect(panel.getByText(/已嘗試 1 次/)).toBeVisible();
  await expect(panel.getByText(/NO_MATCH/)).toBeVisible();
  await panel.getByText(/管理固定名單/).click();
  await panel.getByRole("checkbox", { name: "3711" }).uncheck();
  await panel.getByLabel("新增股票代號").fill("2330");
  await panel.getByRole("button", { name: "加入名單" }).click();
  await panel.getByRole("button", { name: "儲存名單" }).click();
  await expect(panel.getByText("固定名單已儲存並讀回。")).toBeVisible();
  await page.reload();
  await panel.getByText(/管理固定名單/).click();
  await expect(panel.getByRole("checkbox", { name: "3711" })).not.toBeChecked();
  await expect(panel.getByRole("checkbox", { name: "2330" })).toBeChecked();
  expect(writes).toHaveLength(1);
});
