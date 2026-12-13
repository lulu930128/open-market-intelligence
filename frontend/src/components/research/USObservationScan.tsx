"use client";

import { useEffect, useRef, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import styles from "./ResearchCandidates.module.css";

type Job = { id: number; status: string; progress_current: number; progress_total: number;
  message?: string; error_message?: string; result?: { fixed_pending?: string[]; fixed_unavailable?: string[]; created?: number; nominated?: number; data_blocked?: number; stop_reason?: string | null } };
type Read = { schedule: { enabled: boolean; state: string; next_check_at?: string | null }; job: Job | null };
const endpoint = "/api/research/trade-proposals/us-watchlist-scan";

export default function USObservationScan({ onCompleted }: { onCompleted: () => void }) {
  const [read, setRead] = useState<Read | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const completed = useRef<number | null>(null);
  const callback = useRef(onCompleted);
  useEffect(() => { callback.current = onCompleted; }, [onCompleted]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    async function load() {
      try {
        const value = await fetchJson<Read>(endpoint, undefined, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setRead(value); setError(""); failures = 0;
        if (value.job && ["queued", "running", "paused"].includes(value.job.status)) {
          timer = setTimeout(() => void load(), 5000);
        } else if (value.job?.status === "success" && completed.current !== value.job.id) {
          completed.current = value.job.id; callback.current();
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setError(String(error));
          if (++failures <= 3) timer = setTimeout(() => void load(), 5000 * failures);
        }
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [refresh]);
  async function start() {
    setBusy(true); setError("");
    try {
      await requestJson<Job>(endpoint, { method: "POST", body: "{}" });
      setRefresh(v => v + 1);
    } catch (error) { setError(String(error)); }
    finally { setBusy(false); }
  }
  const active = !!read?.job && ["queued", "running", "paused"].includes(read.job.status);
  const result = read?.job?.result;
  return <section className={styles.panel}>
    <h2>美股自選股 · 盤後自動</h2>
    <p>同一工作依序補齊所需歷史、檢查流動性、計算技術評分，再替合格觀察做進出場分析。</p>
    <p role="status">{read?.job ? `工作 ${read.job.id} · ${read.job.progress_current}/${read.job.progress_total} · ${active ? "處理中" : read.job.status === "success" ? "已結束" : "需要檢查"}` : "尚無掃描工作"}</p>
    {read?.job?.message && active && <p>{read.job.message}</p>}
    {result && <p>{active ? "已完成批次：" : "本次結果："}新增觀察 {result.created ?? 0} · 程式提名 {result.nominated ?? 0} · 資料未齊 {result.data_blocked ?? 0}</p>}
    {!!result?.fixed_pending?.length && <p role="status">固定研究待補資料 · {result.fixed_pending.join("、")}</p>}
    {!!result?.fixed_unavailable?.length && <p role="status">固定研究資料不可取得 · {result.fixed_unavailable.join("、")}</p>}
    {(result?.stop_reason || read?.job?.error_message) && <p role="alert">{result?.stop_reason || read?.job?.error_message}</p>}
    {read && <p className={styles.muted}>排程{read.schedule.enabled ? "已啟用" : "未啟用"}；使用紐約已完成交易日。市場掃描檢查啟用中的自選股，固定名單另外保留逐股研究。</p>}
    <div className={styles.actions}><button disabled={busy || active} onClick={() => void start()}>{busy ? "送出中…" : "掃描自選股並補資料"}</button>
      <button disabled={busy} onClick={() => setRefresh(v => v + 1)}>重新讀取進度</button></div>
    {error && <p role="alert" className={styles.error}>{error}</p>}
  </section>;
}
