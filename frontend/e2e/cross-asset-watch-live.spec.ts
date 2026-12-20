import {test,expect} from "@playwright/test";

test.describe("Cross-asset watch",()=>{
  test.skip(process.env.OMI_LIVE_BROWSER_ACCEPTANCE !== "1","Requires the OMI runtime");
  test("Daily overview, category switching and small screen",async({page},info)=>{
    test.setTimeout(100000);
    const errors:string[]=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.setViewportSize({width:1500,height:940});
    await page.goto("/?market=crypto",{waitUntil:"domcontentloaded"});
    const watch=page.getByTestId("cross-asset-watch");
    const rows=watch.locator("tbody tr");
    await expect(rows).toHaveCount(8,{timeout:45000});
    await watch.screenshot({path:info.outputPath("watch.png")});
    for (const [group,n] of [["金屬",3],["能源",3],["外匯",9],["加密貨幣",9],["全部",24]] as const){
      await watch.getByRole("button",{name:group,exact:true}).click();
      await expect(rows).toHaveCount(n);
    }
    await watch.getByRole("button",{name:"重讀快取"}).click();
    await expect(watch.getByRole("button",{name:"重讀快取"})).toBeEnabled();
    await page.setViewportSize({width:390,height:840});
    const scroll=watch.getByLabel("各市場日線比較");
    expect(await scroll.evaluate(e=>e.scrollWidth>e.clientWidth)).toBeTruthy();
    await watch.screenshot({path:info.outputPath("watch-small.png")});
    await page.setViewportSize({width:1500,height:940});
    await rows.first().getByRole("button").click();
    await expect(watch).not.toHaveAttribute("open","");
    expect(errors).toEqual([]);
    console.log(info.outputPath("watch.png"));
  });
  test("Read-only research context and updates",async({page})=>{
    test.setTimeout(70000);
    const posts:string[]=[];
    await page.route("**/ohlcv/refresh?**",async route=>{
      posts.push(route.request().url());
      await route.fulfill({json:{status:"success",error_count:0,skipped_count:0}});
    });
    await page.goto("/research?market=TW",{waitUntil:"domcontentloaded"});
    const watch=page.getByTestId("cross-asset-watch");
    await watch.locator("summary").first().click();
    await expect(watch.locator("tbody tr")).toHaveCount(8,{timeout:30000});
    expect(posts).toEqual([]);
    await watch.getByRole("button",{name:/更新本組日線/}).click();
    await expect(watch).toContainText("已請求 8 項");
    expect(posts).toHaveLength(8);
    expect(posts.filter(x=>x.includes("research=true"))).toHaveLength(2);
    expect(posts.every(x=>x.includes("interval=1d"))).toBeTruthy();
  });
});
