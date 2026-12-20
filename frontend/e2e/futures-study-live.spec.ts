import { test, expect } from "@playwright/test";

test.describe("TW futures research", () => {
  test.skip(process.env.OMI_LIVE_BROWSER_ACCEPTANCE !== "1", "Needs a local daily futures snapshot.");
  test("TMF months and one target, with isolated settings write", async ({page}) => {
    test.setTimeout(100000);
    const errors: string[] = [];
    page.on("pageerror",err=>errors.push(err.message));
    await page.goto("/?market=tw&futures=TMF",{waitUntil:"domcontentloaded"});
    const table = page.locator("section").filter({has:page.getByRole("heading",{name:"TMF 分月比較"})}).last();
    await expect(table.locator("tbody tr").first()).toBeVisible({timeout:35000});
    console.log("TMF rows",await table.locator("tbody tr").count());
    await page.getByText("TMF · 單一 TP 與資金試算",{exact:true}).click();
    const details=page.locator("details").filter({hasText:"TMF · 單一 TP 與資金試算"}).last();
    await details.getByLabel("期貨進場價").fill("30000");
    await details.getByLabel("停損價").fill("30100");
    await details.getByLabel("單一停利價 TP").fill("29750");
    await details.getByRole("button",{name:"試算單一目標"}).click();
    await expect(details.getByRole("status")).toContainText("2.5 R");
    await expect(details.getByRole("status")).toContainText("退出 1 口");
    const prefs = {margin_twd:50000,loss_twd:2000,max_contracts:2};
    let saved;
    await page.route("**/settings/futures-research*",async route=>{
      if (route.request().method()==="PUT"){
        saved=route.request().postDataJSON();
        return route.fulfill({json:saved});
      }
      return route.continue();
    });
    await page.getByRole("button",{name:/開啟設定|Open settings/}).first().click();
    await page.getByText("期貨研究上限",{exact:true}).click();
    for(const [key,value] of Object.entries(prefs)){
      await page.locator('input[name="'+key+'"]:visible').fill(String(value));
    }
    await page.getByRole("button",{name:"儲存期貨設定"}).click();
    await expect(page.getByText("已儲存，請重新試算。")).toBeVisible();
    expect(saved).toEqual(prefs);
    expect(errors).toEqual([]);
  });

  test("Short stock routes to mini futures first",async ({page})=>{
    test.setTimeout(75000);
    await page.goto("/research?market=TW",{waitUntil:"domcontentloaded"});
    const board=page.getByTestId("swing-board");
    await board.locator("summary").first().click();
    await board.getByLabel("波段方向").selectOption("short");
    await board.getByLabel("波段研究代號").fill("2330");
    await board.getByText("比較進場方案").click();
    await board.getByText("股票期貨做空 · 單一 TP 與資金試算",{exact:true}).click();
    const study=board.locator("details").filter({hasText:"股票期貨做空 · 單一 TP"}).last();
    await expect(study.getByLabel("商品").locator("option").first()).toContainText("QFF 小型");
    await study.getByLabel("合約月").fill("202701");
    await study.getByLabel("期貨進場價").fill("1000");
    await study.getByLabel("停損價").fill("1005");
    await study.getByLabel("單一停利價 TP").fill("990");
    await study.getByRole("button",{name:"試算單一目標"}).click();
    await expect(study.getByRole("status")).toContainText("停損風險 500 元");
  });
});
