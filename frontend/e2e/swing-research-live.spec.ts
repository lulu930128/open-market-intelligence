import { expect, test } from "@playwright/test";

test.describe("Wave research board", () => {
  test.skip(process.env.OMI_LIVE_BROWSER_ACCEPTANCE !== "1", "Requires released TW and US scans.");
  for (const [market, symbol] of [["TW", "2330"], ["US", "RTX"]]) {
    test(market + " ranking, pagination and structure", async ({ page }) => {
      test.setTimeout(140_000);
      await page.goto("/research?market=" + market);
      const board = page.getByTestId("swing-board");
      const response = page.waitForResponse(r => r.url().includes("/swing-board?"));
      await board.locator("summary").first().click();
      const data = await (await response).json();
      expect(data).toMatchObject({market, version: "swing.v2", execution_ready: false});
      const rows = board.locator("tbody tr:visible");
      await expect(rows.first()).toContainText(data.items[0].symbol);
      if (data.candidates > 30) {
        await board.getByRole("button", {name: "下一頁"}).click();
        await expect(rows.first()).toContainText(/^31\s/, {timeout: 30000});
      }
      await board.getByLabel("波段研究代號").fill(symbol);
      await board.getByRole("button", {name: "比較進場方案"}).click();
      const view = page.getByTestId("swing-study");
      await expect(view).toContainText(symbol, {timeout: 75000});
      await view.getByText("相似行情下的觸價與守穩").click();
      await view.getByText("歷史試單、加減碼與動態保護").click();
      await expect(view).toContainText("不會修改委託");
    });
  }
});
