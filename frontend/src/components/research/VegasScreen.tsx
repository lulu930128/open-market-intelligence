"use client";

import { useEffect, useState } from "react";
import { fetchJson } from "@/lib/api";
import { buildDashboardHref } from "@/components/market-dashboard/selection/dashboardRoutes";
import type { VegasPoint } from "../stock-detail/VegasTunnel";
import type { ChartPoint } from "@/types/market";
import StockKLineChart, { defaultIndicators } from "../StockKLineChart";
import styles from "./ResearchCandidates.module.css";

type Screen = {
  basis: string;
  universe: number;
  checked: number;
  ready: number;
  weighted: number;
  rejected?: Record<string, number>;
  repaired?: number;
  items: (VegasPoint & { symbol: string; name: string | null; sessions?: number })[];
};

type Market = "TW" | "US";
const base = "/api/research/trade-proposals/vegas";

function StudyChart({ market, symbol, basis }: { market: Market; symbol: string; basis: string }) {
  type Chart = { market: Market; symbol: string; basis: string; points: VegasPoint[]; candles: ChartPoint[];
    repairs: Record<string, Record<string, string>> };
  const [chart, setChart] = useState<Chart | null>();
  useEffect(() => {
    const controller = new AbortController();
    fetchJson<Chart>(base + "/history/" + encodeURIComponent(symbol), { market, basis }, { signal: controller.signal })
      .then(value => {
        if (value.symbol !== symbol || value.market !== market || value.basis !== basis) throw new Error("History mismatch");
        if (!controller.signal.aborted) setChart(value);
      })
      .catch(() => { if (!controller.signal.aborted) setChart(null); });
    return () => controller.abort();
  }, [market, symbol, basis]);
  if (!chart) return <p role="status">{chart === null ? "該日無合格的研究日 K。" : "讀取研究日 K…"}</p>;
  const repairs = Object.keys(chart.repairs);
  return <>
    <p>{symbol} · Yahoo Finance 還原日 K · 截至 {basis}
      {repairs.length > 0 && " · 交易所補件 " + repairs.join("、")}</p>
    <StockKLineChart chartData={chart.candles} vegasPoints={chart.points}
      indicators={{ ...defaultIndicators, ma: false }} label={symbol + " · Vegas"} />
  </>;
}

export default function VegasScreen({ market }: { market: Market }) {
  const [history, setHistory] = useState(market === "US");
  const [symbol, setSymbol] = useState("");
  const [signal, setSignal] = useState("");
  const [result, setResult] = useState<Screen | null>();
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!signal) return;
    const controller = new AbortController();
    fetchJson<Screen>(history ? base + "/history" : base, history ? { signal, market } : { signal }, { signal: controller.signal })
      .then(data => {
        if (!Array.isArray(data.items)) throw new Error("Invalid Vegas screen");
        if (!controller.signal.aborted) setResult(data);
      })
      .catch(() => { if (!controller.signal.aborted) setResult(null); });
    return () => controller.abort();
  }, [signal, revision, history, market]);
  return <section className={styles.panel}>
    <div className={styles.toolbar}>
      {market === "TW" && <label>資料來源<select value={history ? "history" : "rotation"} onChange={event => {
        setResult(undefined);
        setSymbol("");
        setHistory(event.target.value === "history");
      }}>
        <option value="rotation">中線輪巡</option>
        <option value="history">第三方歷史研究</option>
      </select></label>}
      <label>中線掃描 · 日 K<select value={signal} onChange={event => {
        setResult(undefined);
        setSymbol("");
        setSignal(event.target.value);
      }}>
        <option value="">選擇 Vegas 訊號</option>
        <option value="pullback">Vegas 回踩</option>
        <option value="breakout">Vegas 突破</option>
      </select></label>
      {signal && <button type="button" onClick={() => {
        setResult(undefined);
        setRevision(value => value + 1);
      }}>重新讀取</button>}
    </div>
    {signal && (result === undefined ? <p role="status">讀取中…</p>
      : result === null ? <p role="alert">無法讀取 Vegas 掃描結果。</p>
      : <>
        {history && <p>Yahoo Finance 五年日 K · 匯入快照 · 還原價格</p>}
        <p>{result.basis} · {result.universe ? `已評估 ${result.checked}／${result.universe} 檔，短帶可判定 ${result.ready} 檔，長帶可加權 ${result.weighted} 檔` : "尚無當日中線掃描紀錄"}</p>
        {history && result.rejected && <details>
          <summary>資料檢查與排除原因</summary>
          <p>以最近 936 個交易日為上限，連續 170 根可判斷訊號，676 根可加權。
            近五日有資料的收盤價與 {market === "TW" ? "台股交易所" : "Alpaca"} 比對，基準日必須有對照價格。</p>
          {market === "TW" && <p>其中 {result.repaired} 檔採用交易所報表補件。</p>}
          <p>連續日 K 不足 {result.rejected.insufficient ?? 0} 檔 · 無基準日對照 {result.rejected.no_reference ?? 0} 檔
            · 收盤不符 {result.rejected.close_mismatch ?? 0} 檔 · 標的不符 {result.rejected.identity ?? 0} 檔
            · 未取得 {result.rejected.missing ?? 0} 檔 · 其他檢查失敗 {["order","receipt","invalid"].reduce((n, key) => n + (result.rejected?.[key] ?? 0), 0)} 檔</p>
        </details>}
        {history && <form className={styles.toolbar} onSubmit={event => {
          event.preventDefault();
          setSymbol(String(new FormData(event.currentTarget).get("symbol")).trim().toUpperCase());
        }}>
          <label>研究日 K<input name="symbol" required maxLength={12} placeholder={market === "TW" ? "2330" : "AAPL"} /></label>
          <button>查看雙通道</button>
        </form>}
        {history && symbol && <StudyChart key={symbol + result.basis} market={market} symbol={symbol} basis={result.basis} />}
        {result.checked === 0 && result.universe > 0 && <p>當日尚未產生 Vegas 資料。</p>}
        {result.ready > 0 && !result.items.length && <p>可判定的股票中沒有符合訊號的個股。</p>}
        {result.items.map(row => <p key={row.symbol}>
          {history ? <button type="button" onClick={() => setSymbol(row.symbol)}>{row.symbol} {row.name} · {row.sessions} 根</button>
            : <a href={buildDashboardHref({ market: "tw", stockId: row.symbol })}>{row.symbol} {row.name}</a>}
          {" · "}{row.retest ? "突破後回踩" : row.signal === "pullback" ? "回踩" : "突破"}
          {" · "}EMA 144／169　{row.ema144.toFixed(2)}／{row.ema169.toFixed(2)}
          {" · "}{row.weight === null ? "長帶資料不足" : row.weight > 0 ? "多頭長帶 +1"
            : row.weight < 0 ? `上方長帶距離 ${row.distance_pct?.toFixed(2)}%（−1）` : "長帶中性"}
        </p>)}
      </>)}
  </section>;
}
