import { expect, test } from "@playwright/test";

test("部分對帳與授權遺失回應依原回執恢復", async ({ page }) => {
  const spec = {
    plan_id: "p",
    account_ref: "fake",
    symbol: "2330",
    venue: "TWSE",
    lot: "Odd",
    position_type: "cash",
    quantity: 900,
    position_id: "held",
    entry_limit: null,
    stop_loss: "80",
    targets: [],
    valid_from: "2026-12-04",
    valid_until: "2026-12-10",
    until_cancelled: false,
  };
  const requests: Record<string, unknown>[] = [];
  const plan = {
    plan: spec,
    created_spec: spec,
    state: "DRAFT",
    entry_state: "DRAFT",
    revision: 1,
    digest: "a".repeat(64),
    managed_quantity: 870,
    managed_quantity_upper: 900,
    reasons: ["PARTIAL_ALLOCATION_DISPUTED"],
    entry_filled: 0,
    entry_reserved: 0,
    entry_remaining: 0,
    tp_working_quantity: 0,
    orders: [],
    requests,
  };
  const catalog = {
    contract: "omi.trade-plans.v1",
    market: "TW",
    account_ref: "fake",
    plans: [
      plan,
      {
        ...plan,
        plan: { ...spec, plan_id: "b" },
        state: "ARCHIVED",
        archived: true,
        managed_quantity: 20,
        managed_quantity_upper: 20,
        protection_enabled: false,
      },
    ],
    positions: [
      {
        position_id: "held",
        symbol: "2330",
        position_type: "cash",
        broker_reported_quantity: 970,
        managed_quantity: 940,
        unmanaged_quantity: 0,
        disputed_quantity: 30,
        reconciliation_status: "ALLOCATION_CONFLICT",
        state: "RECONCILING",
      },
    ],
  };
  let writes = 0;
  let receipt: Record<string, unknown> = {};
  await page.route("**/*", async (route) => {
    const r = route.request();
    if (r.url().includes("/conditional-candidates/trade-plans")) {
      if (r.method() === "GET") return route.fulfill({ json: catalog });
      writes++;
      expect(r.url()).toMatch(/\/p\/arm$/);
      receipt = {
        ...r.postDataJSON(),
        action: "arm",
        outcome: "APPLIED",
        revision: 2,
      };
      expect(receipt.expected_digest).toEqual(plan.digest);
      expect(receipt.expected_revision).toEqual(1);
      plan.state = "ARMED";
      plan.revision = 2;
      requests.push({ ...receipt, request_id: "different" });
      return route.abort();
    }
    if (r.method() !== "GET" || r.url().includes("/conditional-candidates/"))
      return route.abort();
    return route.continue();
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/exit-plans");
  const region = page.getByRole("region", { name: "台股交易計畫" });
  const read = region.getByText("讀取持倉與計畫");
  await read.click();
  await expect(
    region.getByRole("cell", { name: "30", exact: true }),
  ).toBeVisible();
  await expect(region.getByText(/管理 870 至 900/).first()).toBeVisible();
  page.once("dialog", (d) => d.accept());
  await region.getByText("確認授權", { exact: true }).click();
  await expect(region.getByText(/控制結果待核對/)).toBeVisible();
  await page.reload();
  await read.click();
  await expect(region.getByText(/控制結果待核對/)).toBeVisible();
  const b = region.getByRole("article").filter({ hasText: "管理 20 至 20" });
  await expect(b.getByText("啟用保護", { exact: true })).toBeEnabled();
  await b.getByText("修改規格").click();
  await region.getByLabel("修改理由").fill("保留這份編輯");
  requests.push(receipt);
  await read.click();
  await expect(region.getByText(/控制結果待核對/)).toHaveCount(0);
  await expect(region.getByLabel("修改理由")).toHaveValue("保留這份編輯");
  expect(writes).toBe(1);
  expect(await region.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBe(
    true,
  );
});
