"use client";

import { useEffect, useState, type FormEvent } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import styles from "./ResearchCandidates.module.css";
import ScreeningSettings from "./ScreeningSettings";

export const factorNames: Record<string, string> = {
  trend: "均線趨勢", momentum: "MACD 動能", rsi: "RSI 強弱",
  directional_strength: "ADX 方向強度", money_flow: "MFI 量價資金",
};
type Policy = { automatic_analysis: boolean; minimum_score: number; daily_weight: number; weekly_weight: number; factors: Record<string, number>; minimum_average_volume?: number; minimum_average_turnover?: number; minimum_active_sessions?: number };

export default function ObservationSettings({ market = "TW" }: { market?: "TW" | "US" }) {
  return market === "TW" ? <ScreeningSettings /> : <LegacyObservationSettings market={market} />;
}

function LegacyObservationSettings({ market }: { market: "TW" | "US" }) {
  const endpoint = `/api/settings/observation-screening${market === "US" ? "?market=US" : ""}`;
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetchJson<{ settings: Policy }>(endpoint, undefined, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setPolicy(value.settings); })
      .catch(error => { if (!controller.signal.aborted) setError(String(error)); });
    return () => controller.abort();
  }, [endpoint]);
  async function save(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError(""); setMessage("");
    try {
      const result = await requestJson<{ settings: Policy }>(endpoint, { method: "PUT", body: JSON.stringify(policy) });
      setPolicy(result.settings); setMessage("已保存；下一輪排程使用新權重重新評估。已保存的觀察保留當時證據。");
    } catch (error) { setError(error instanceof Error ? error.message : "保存失敗"); }
    finally { setBusy(false); }
  }
  return <section className={styles.panel}><details><summary>盤後自動 · 技術觀察條件</summary>
    <p>{market === "US" ? "僅掃描啟用中的美股自選股，先檢查最近 20 個交易日的成交量與流動性。" : "先排除成交金額不足 500 萬元的股票。"}再依日／週線技術評分選出值得觀察的標的，進入盤後自動後才做 Price Map 與進出場分析。</p>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    {!policy ? <p>讀取設定中…</p> : <form onSubmit={save} className={styles.editor}>
      <div className={styles.editGrid}>
        {market === "US" && ([ ["minimum_average_volume", "最低日均量（股）", 1000000000], ["minimum_average_turnover", "最低日均成交金額（USD，收盤價估算）", 1000000000000], ["minimum_active_sessions", "最近 20 日最低有成交天數", 20] ] as const).map(([key, label, max]) =>
          <label key={key}>{label}<input required type="number" min={key === "minimum_active_sessions" ? 1 : 0} max={max} step="1" value={policy[key] ?? ""}
            onChange={event => setPolicy({ ...policy, [key]: Number(event.target.value) })} /></label>)}
        {([ ["minimum_score", "合格分數（1～100）", 100], ["daily_weight", "日線比重", 10], ["weekly_weight", "週線比重", 10] ] as const).map(([key, label, max]) =>
          <label key={key}>{label}<input required type="number" min="0.1" max={max} step="0.1" value={policy[key]}
            onChange={event => setPolicy({ ...policy, [key]: Number(event.target.value) })} /></label>)}
        {Object.entries(policy.factors).map(([key, value]) => <label key={key}>{factorNames[key] ?? key} 權重
          <input required type="number" min="0" max="10" step="0.1" value={value}
            onChange={event => setPolicy({ ...policy, factors: { ...policy.factors, [key]: Number(event.target.value) } })} /></label>)}
      </div><p className={styles.muted}>因子權重設為 0 即停用。指標週期與門檻沿用全域技術分析設定。分數為 −100～100；多方須達正門檻，空方須達負門檻。缺少啟用因子的資料時不判定合格。</p>
      <label className={styles.check}><input type="checkbox" checked={policy.automatic_analysis}
        onChange={event => setPolicy({ ...policy, automatic_analysis: event.target.checked })} />合格後自動做詳細進出場分析，完成結構列入程式提名</label>
      <button disabled={busy}>{busy ? "保存中…" : "保存觀察條件"}</button>
      {message && <p role="status">{message}</p>}
    </form>}
  </details></section>;
}
