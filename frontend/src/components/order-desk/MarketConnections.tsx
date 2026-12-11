"use client";

import { useState } from "react";
import { fetchJson } from "@/lib/api";
import styles from "./ExitPlans.module.css";

type Market = "TW" | "US";
type Status = { pid?: number; broker_session?: string; connection?: {
  market: Market; actual?: string; trade_date?: string; ready?: boolean;
  foreground_admission?: { state?: string };
} };

function MarketConnection({ market, name }: { market: Market; name: string }) {
  const [status, setStatus] = useState<Status>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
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
    </> : "尚未讀取")}</p>
  </div>;
}

export default function MarketConnections() {
  return <section className={styles.section} aria-label="各市場執行狀態">
    <h2>各市場執行狀態</h2>
    <div className={styles.grid}><MarketConnection market="TW" name="台股" /><MarketConnection market="US" name="美股" /></div>
  </section>;
}
