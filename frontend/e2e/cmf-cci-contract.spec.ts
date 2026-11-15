import { expect, test } from "@playwright/test";
import { defaultIndicatorParameters, professionalIndicatorCategoryGroups } from "@/components/stock-k-line/indicatorCatalog";
import { projectTaiwanIndicatorMenu } from "@/components/stock-k-line/taiwanIndicatorMenu";
import { projectStockKLineData } from "@/components/stock-k-line/indicatorProjection";
import { buildSeriesData } from "@/components/chart/lightweight-chart/indicatorSeriesProjection";
import { indicatorProjectionScope } from "@/components/stock-k-line/indicatorAuthority";
import type { ChartPoint, StockIndicatorPoint, TaiwanTechnicalCapabilityContract } from "@/types/market";

const params = { ...defaultIndicatorParameters, cmfPeriod: 17, cciPeriod: 23 };
const bars: ChartPoint[] = ["2026-11-09", "2026-11-10", "2026-11-11"].map(time => ({
  time, open: 100, high: 102, low: 99, close: 101, volume: 1000,
  trade_value: null, transaction_count: null,
}));
const points: StockIndicatorPoint[] = bars.map((bar, index) => ({
  ...bar, change: null, change_pct: null, ma: {}, volume_ma: {},
  calculation_role: "backend_authoritative", algorithm_version: "tw.technical.indicators.v5",
  price_basis: "analysis_adjusted", parameter_contract: { cmf_period: 17, cci_period: 23 },
  cmf: { cmf17: [-0.25, 0, null][index] }, cci: { cci23: [-100, 0, null][index] },
}));

test("CMF and CCI menu follows current Backend capabilities and periods", () => {
  const contract: TaiwanTechnicalCapabilityContract = {
    contract_version: "tw.technical.capabilities.v1", algorithm_version: "tw.technical.indicators.v5",
    calculation_owner: "TaiwanTechnicalService", frontend_fallback_allowed: false,
    parameter_contract: { authority: "backend", defaults: {}, ranges: {} },
    indicators: { cmf: { status: "available" }, cci: { status: "available" } },
  };
  const options = projectTaiwanIndicatorMenu(professionalIndicatorCategoryGroups, contract, "1d", params)
    .flatMap(group => group.options);
  expect(options.find(option => option.key === "cmf")).toMatchObject({ status: "available", canonicalDescription: "CMF 17" });
  expect(options.find(option => option.key === "cci")).toMatchObject({ status: "available", canonicalDescription: "CCI 23" });
  expect(projectTaiwanIndicatorMenu(professionalIndicatorCategoryGroups, null, "1d", params)
    .flatMap(group => group.options).filter(option => ["cmf", "cci"].includes(option.key))
    .every(option => option.status === "unavailable")).toBe(true);
});

test("both chart projections preserve Backend zero negative null and parameter authority", () => {
  const projected = projectStockKLineData({ chartData: bars, indicatorData: points,
    benchmarkData: [], params, latestPreviousClose: null, allowCanonicalFallback: false });
  expect(projected.map(point => point.cmf20)).toEqual([-0.25, 0, null]);
  expect(projected.map(point => point.cci20)).toEqual([-100, 0, null]);
  const series = buildSeriesData(bars, points, "volume", "date", params, [], false);
  expect(series.lines.cmf.map(point => point.value)).toEqual([-0.25, 0]);
  expect(series.lines.cci.map(point => point.value)).toEqual([-100, 0]);
  expect(indicatorProjectionScope(points, bars, { indicators: { cmf: true, cci: true }, parameters: params,
    canonicalAuthority: "backend" })).toBe("backend_authoritative");
  const wrongParams = { ...params, cmfPeriod: 20, cciPeriod: 20 };
  const missing = buildSeriesData(bars, points, "volume", "date", wrongParams, [], false);
  expect(missing.lines.cmf).toEqual([]);
  expect(missing.lines.cci).toEqual([]);
  expect(indicatorProjectionScope(points, bars, { indicators: { cmf: true, cci: true }, parameters: wrongParams,
    canonicalAuthority: "backend" })).toBe("backend_unavailable");
});
