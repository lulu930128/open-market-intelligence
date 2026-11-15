import { expect, test } from "@playwright/test";
import { defaultIndicatorParameters, professionalIndicatorCategoryGroups, defaultIndicators } from "@/components/stock-k-line/indicatorCatalog";
import { filterTaiwanIndicatorPreset, projectTaiwanIndicatorMenu } from "@/components/stock-k-line/taiwanIndicatorMenu";
import { projectStockKLineData } from "@/components/stock-k-line/indicatorProjection";
import { buildSeriesData } from "@/components/chart/lightweight-chart/indicatorSeriesProjection";
import { indicatorProjectionScope } from "@/components/stock-k-line/indicatorAuthority";
import type { ChartPoint, StockIndicatorPoint, TaiwanTechnicalCapabilityContract } from "@/types/market";
import { execFileSync } from "node:child_process";
import path from "node:path";

const params = { ...defaultIndicatorParameters, williamsRPeriod: 3, keltnerPeriod: 3,
  keltnerAtrPeriod: 2, keltnerMultiplier: 1.5, supertrendAtrPeriod: 2, supertrendMultiplier: 2 };
const bars: ChartPoint[] = ["2026-11-09", "2026-11-10", "2026-11-11"].map(time => ({
  time, open: 100, high: 102, low: 99, close: 101, volume: 1000, trade_value: null, transaction_count: null,
}));
const points: StockIndicatorPoint[] = bars.map((bar, index) => ({
  ...bar, change: null, change_pct: null, ma: {}, volume_ma: {},
  calculation_role: "backend_authoritative", algorithm_version: "tw.technical.indicators.v5",
  price_basis: "analysis_adjusted", parameter_contract: {
    williams_r_period: 3, keltner_period: 3, keltner_atr_period: 2, keltner_multiplier: 1.5,
    supertrend_atr_period: 2, supertrend_multiplier: 2,
  },
  williams_r: { williams_r3: [-100, 0, null][index] },
  keltner: { upper: [103, 104, null][index], middle: [100, 101, null][index], lower: [97, 98, null][index] },
  supertrend: { value: [97, 104, null][index], direction: [1, -1, null][index] },
}));

test("Keltner, SuperTrend and Williams follow capability and current parameters", () => {
  const contract: TaiwanTechnicalCapabilityContract = {
    contract_version: "tw.technical.capabilities.v1", algorithm_version: "tw.technical.indicators.v5",
    calculation_owner: "TaiwanTechnicalService", frontend_fallback_allowed: false,
    parameter_contract: { authority: "backend", defaults: {}, ranges: {} },
    indicators: { keltner: { status: "available" }, supertrend: { status: "available" }, williams_r: { status: "available" } },
  };
  const groups = projectTaiwanIndicatorMenu(professionalIndicatorCategoryGroups, contract, "1d", params);
  const options = Object.fromEntries(groups.flatMap(group => group.options).map(option => [option.key, option]));
  expect(options.keltner).toMatchObject({ status: "available", canonicalDescription: "Keltner EMA 3 / ATR 2 × 1.5" });
  expect(options.supertrend.status).toBe("available");
  expect(options.williamsR).toMatchObject({ status: "available", canonicalDescription: "Williams %R 3" });
  const preset = { ...defaultIndicators, keltner: true, supertrend: true, williamsR: true };
  expect(filterTaiwanIndicatorPreset(preset, groups)).toMatchObject({ keltner: true, supertrend: true, williamsR: true });
  expect(filterTaiwanIndicatorPreset(preset, projectTaiwanIndicatorMenu(professionalIndicatorCategoryGroups, null, "1d", params)))
    .toMatchObject({ keltner: false, supertrend: false, williamsR: false });
});

test("both projections retain zero, negative, gaps and direction without local recalculation", () => {
  const projected = projectStockKLineData({ chartData: bars, indicatorData: points, benchmarkData: [],
    params, latestPreviousClose: null, allowCanonicalFallback: false });
  expect(projected.map(point => point.williamsR14)).toEqual([-100, 0, null]);
  expect(projected.map(point => point.keltnerUpper)).toEqual([103, 104, null]);
  expect(projected.map(point => point.supertrendUp)).toEqual([97, null, null]);
  expect(projected.map(point => point.supertrendDown)).toEqual([null, 104, null]);
  for (const allowFallback of [false, true]) {
    const result = buildSeriesData(bars, points, "volume", "date", params, [], allowFallback);
    expect(result.lines.williamsR.map(point => point.value)).toEqual([-100, 0]);
    expect(result.lines.keltnerUpper.map(point => point.value)).toEqual([103, 104]);
    expect(result.lines.supertrendUp.map(point => "value" in point ? point.value : null)).toEqual([97, null, null]);
    expect(result.lines.supertrendDown.map(point => "value" in point ? point.value : null)).toEqual([null, 104, null]);
  }
  expect(indicatorProjectionScope(points, bars, { indicators: { keltner: true, supertrend: true, williamsR: true },
    parameters: params, canonicalAuthority: "backend" })).toBe("backend_authoritative");
});

test("ordinary SVG chart emits channel and direction paths and excludes mismatched values", async ({ page }) => {
  const indicators = { ...defaultIndicators, keltner: true, supertrend: true, williamsR: true };
  const chartBars = bars.flatMap(bar => [bar, bar]).map((bar, index) => ({ ...bar, time: `2026-11-${String(index + 1).padStart(2, "0")}` }));
  const chartPoints = points.flatMap(point => [point, point]).map((point, index) => ({ ...point, time: chartBars[index].time }));
  const render = (indicatorParameters = params) => execFileSync(process.execPath, [path.resolve("scripts/render-technical-r2bc.cjs")], {
    encoding: "utf8", timeout: 15000, input: JSON.stringify({
    chartData: chartBars, indicatorData: chartPoints, label: "2330", indicators, indicatorParameters,
    canonicalIndicatorAuthority: "backend",
  }) });
  const html = render();
  expect(html).not.toContain("NaN");
  expect(html.match(/data-indicator="keltner"[^>]*>(.*?)<\/g>/)?.[1].match(/<path/g)).toHaveLength(3);
  expect(html.match(/data-indicator="supertrend"[^>]*>(.*?)<\/g>/)?.[1].match(/<path/g)).toHaveLength(2);
  const mismatched = render({ ...params, keltnerPeriod: 17, supertrendAtrPeriod: 12 });
  expect(mismatched.match(/data-indicator="keltner"[^>]*>(.*?)<\/g>/)?.[1]).toBe("");
  expect(mismatched.match(/data-indicator="supertrend"[^>]*>(.*?)<\/g>/)?.[1]).toBe("");
  await page.setContent(`<style>svg{width:100%;height:auto}body{background:#fff;color:#172033;font:14px sans-serif}
    .stroke-omi-chart-sky{stroke:#0b83bb}.stroke-omi-market-up{stroke:#db423d}
    .stroke-omi-market-down{stroke:#169a69}</style>${html}`);
  await expect(page.locator('[data-indicator="keltner"] path')).toHaveCount(3);
  await expect(page.locator('[data-indicator="supertrend"] path')).toHaveCount(2);
  for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    const bounds = await page.locator('[data-indicator="keltner"] path').first().boundingBox();
    expect(bounds?.width).toBeGreaterThan(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport.width);
    for (const line of await page.locator('[data-indicator="supertrend"] path').all()) {
      expect((await line.boundingBox())?.width).toBeGreaterThan(0);
    }
    await page.screenshot({ path: `../docs/exec-plans/active/technical-mcp-integration-20261112/evidence/r2bc-20261112/continuation/svg-${viewport.width}.png`, fullPage: true });
  }
});

test("parameter and timeframe changes cannot reuse incompatible Backend series", () => {
  const changed = { ...params, keltnerPeriod: 20, supertrendMultiplier: 3, williamsRPeriod: 14 };
  for (const data of [points, []]) {
    const result = buildSeriesData(bars, data, "volume", "date", changed, [], false);
    expect(result.lines.williamsR).toEqual([]);
    expect(result.lines.keltnerUpper).toEqual([]);
    expect(result.lines.supertrendUp).toEqual([]);
  }
  expect(indicatorProjectionScope(points, bars, { indicators: { keltner: true }, parameters: changed,
    canonicalAuthority: "backend" })).toBe("backend_unavailable");
});

test("professional chart breaks new indicator lines across missing, incompatible and invalid bars", async ({ page }) => {
  const chartBars = Array.from({ length: 5 }, (_, index) => ({ ...bars[0], time: `2026-11-0${index + 1}` }));
  const chartPoints: StockIndicatorPoint[] = chartBars.map((bar, index) => ({ ...points[0], time: bar.time,
    keltner: { upper: 100 + index, middle: 99 + index, lower: 98 + index },
    williams_r: { williams_r3: -100 + index }, supertrend: { value: 98 + index, direction: 1 },
  }));
  let gapLine = buildSeriesData(chartBars, chartPoints, "volume", "date", params, [], false).lines.keltnerUpper;
  for (const reason of ["missing", "mismatch", "null", "invalid_bar"] as const) {
    const input = structuredClone(chartPoints);
    const inputBars = structuredClone(chartBars);
    if (reason === "missing") input.splice(2, 1);
    if (reason === "mismatch") input[2].parameter_contract = {};
    if (reason === "null") {
      input[2].keltner!.upper = null;
      input[2].williams_r!.williams_r3 = null;
      input[2].supertrend!.value = null;
    }
    if (reason === "invalid_bar") inputBars[2].close = null;
    const result = buildSeriesData(inputBars, input, "volume", "date", params, [], false);
    for (const name of ["keltnerUpper", "williamsR", "supertrendUp"] as const) {
      expect(result.lines[name].filter(point => "value" in point)[1]).toMatchObject({ color: "transparent" });
    }
    if (reason === "missing") gapLine = result.lines.keltnerUpper;
  }
  await page.setContent('<div id="chart" style="width:700px;height:300px"></div>');
  await page.addScriptTag({ path: path.resolve("node_modules/lightweight-charts/dist/lightweight-charts.standalone.production.js") });
  const pixels = await page.evaluate(async (data) => {
    const library = (window as unknown as { LightweightCharts: typeof import("lightweight-charts") }).LightweightCharts;
    const chart = library.createChart(document.getElementById("chart")!, {
      width: 700, height: 300, layout: { background: { type: library.ColorType.Solid, color: "#fff" }, attributionLogo: false },
      rightPriceScale: { visible: false }, timeScale: { visible: false },
      grid: { vertLines: { visible: false }, horzLines: { visible: false } },
    });
    const series = chart.addSeries(library.LineSeries, { color: "#008000", lineWidth: 3,
      priceLineVisible: false, lastValueVisible: false });
    series.setData(data);
    chart.timeScale().fitContent();
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const sample = (left: number, right: number) => {
      const x = (chart.timeScale().timeToCoordinate(data[left].time)! + chart.timeScale().timeToCoordinate(data[right].time)!) / 2;
      const y = (series.priceToCoordinate(data[left].value)! + series.priceToCoordinate(data[right].value)!) / 2;
      const canvas = chart.takeScreenshot();
      const scale = canvas.width / 700;
      const rgba = canvas.getContext("2d")!.getImageData(Math.round(x * scale) - 3, Math.round(y * scale) - 3, 7, 7).data;
      let green = 0;
      for (let index = 0; index < rgba.length; index += 4) {
        if (rgba[index + 1] > rgba[index] + 30 && rgba[index + 1] > rgba[index + 2] + 30) green++;
      }
      return green;
    };
    const visible = sample(0, 1), gap = sample(1, 2);
    series.setData(data.map(({ time, value }) => ({ time, value })));
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const unbrokenControl = sample(1, 2);
    chart.remove();
    return { visible, gap, unbrokenControl };
  }, gapLine);
  expect(pixels.visible).toBeGreaterThan(0);
  expect(pixels.gap).toBe(0);
  expect(pixels.unbrokenControl).toBeGreaterThan(0);
});
