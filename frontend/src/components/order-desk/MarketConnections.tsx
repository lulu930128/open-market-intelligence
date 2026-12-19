"use client";

import { useState } from "react";
import { fetchJson } from "@/lib/api";
import styles from "./ExitPlans.module.css";

type Market = "TW" | "US";
type Status = { pid?: number; broker_session?: string; price_source?: { holding_monitor?: {
  market: Market; inventory_status: string; inventory_received_at?: string | null;
  observed_held_quote_count: number; registered_held_quote_count: number; qualified_held_quote_count: number;
  reported_buy_quote_count: number; last_observed_quote_count: number; as_of: string;
} }; connection?: {
  market: Market; actual?: string; trade_date?: string; ready?: boolean;
  foreground_admission?: { state?: string };
} };

function MarketConnection({ market, name }: { market: Market; name: string }) {
  const [status, setStatus] = useState<Status>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const monitor = status?.price_source?.holding_monitor;
  async function read() {
    setBusy(true);
    try {
      const value = await fetchJson<Status>(`/api/research/conditional-candidates/desk/status?market=${market}`);
      if (value.connection?.market !== market) throw new Error("未取得此市場執行程序的連線證據");
      setStatus(value); setError("");
    } catch (cause) {
      setStatus(undefined); setError(cause instanceof Error ? cause.message : "連線狀態未知");
    } finally { setBusy(false); }
  }
  return <div>
    <button type="button" disabled={busy} onClick={read}>讀取{name}連線</button>
    <p role="status">{busy ? "讀取中…" : error || (status ? <>
      {status.connection?.actual ?? "連線未知"} · SDK {status.broker_session ?? "未知"} · PID {status.pid ?? "未知"}<br />
      工作日期 {status.connection?.trade_date ?? "未知"} · 委託准入 {status.connection?.foreground_admission?.state ?? "未知"}
      <br />
      {monitor?.market === market ? <>
        {monitor.inventory_status === "unavailable" ? "庫存未核實" : <>庫存回報 {monitor.inventory_received_at ?? "時間未知"} ·
          已觀察持倉報價 {monitor.observed_held_quote_count} 組 · 訂閱 {monitor.registered_held_quote_count} 組 ·
          5 秒內合格成交 {monitor.qualified_held_quote_count} 組</>}
        {monitor.reported_buy_quote_count > 0 && <> · 當日買進待核對 {monitor.reported_buy_quote_count} 組</>}
        {monitor.last_observed_quote_count > 0 && <> · 前次觀察 {monitor.last_observed_quote_count} 組</>}
        <br />監控快照 {monitor.as_of}，庫存回報可能不完整。監控不代表已授權出場。
      </> : "尚無持倉監控證據"}
    </> : "尚未讀取")}</p>
  </div>;
}

export default function MarketConnections() {
  return <section className={styles.section} aria-label="各市場執行狀態">
    <h2>各市場執行狀態</h2>
    <div className={styles.grid}><MarketConnection market="TW" name="台股" /><MarketConnection market="US" name="美股" /></div>
  </section>;
}
