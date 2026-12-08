"use client";

import { useEffect, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import styles from "./ResearchCandidates.module.css";
import type { PriceResearch } from "@/types/researchTrade";
import { PriceResearchView } from "./LeftReversalEvidence";

type Receipt = { id: number; status: string; error_message?: string | null; result?: {
  status: string; research_warnings?: string[]; reason_codes?: string[]; proposal_refs?: { creation_id: string }[];
  price_research?: PriceResearch | null;
  price_map?: { status: string; currency: string; reference_price: number; basis_date: string;
    zones: { side: string; lower: number; upper: number; evidence_count: number }[] };
} | null };
const labels: Record<string, string> = { queued: "等待分析", running: "分析中", paused: "等待工作續行",
  watching: "保留觀察，等待進出場條件成立",
  nominated: "已完成，列入程式提名", rejected: "已駁回：進出場分析未達標",
  data_blocked: "分析所需資料尚未齊全", error: "分析失敗", success: "分析已結束" };

export default function ProgramAnalysis({ id, revision, onOpen, onWarnings, historical = false }: {
  id: string; revision: string; onOpen: (id: string) => void; onWarnings: (warnings: string[]) => void; historical?: boolean;
}) {
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const endpoint = `/api/research/trade-proposals/${id}/program-analysis`;
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function read() {
      try {
        const value = await fetchJson<Receipt | null>(endpoint, undefined, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setReceipt(value); onWarnings(value?.result?.research_warnings ?? []); setError("");
        if (value && ["queued", "running", "paused"].includes(value.status)) timer = setTimeout(() => void read(), 5000);
      } catch (error) { if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "無法讀取分析狀態"); }
    }
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [endpoint, refresh, onWarnings]);
  async function start() {
    setBusy(true); setError("");
    try {
      setReceipt(await requestJson<Receipt>(endpoint, { method: "POST", body: JSON.stringify({ expected_revision_id: revision }) }));
      setRefresh(value => value + 1);
    } catch (error) { setError(error instanceof Error ? error.message : "無法啟動分析"); }
    finally { setBusy(false); }
  }
  const status = receipt?.status === "success" ? receipt.result?.status ?? receipt.status : receipt?.status;
  return <div className={styles.monitor}>
    {historical && <p>歷史觀察保留當時證據；請由現行分類產生新觀察後分析。</p>}
    <p role="status">{status ? labels[status] ?? status : "等待詳細分析"}</p>
    {receipt?.result?.reason_codes?.length ? <p className={styles.muted}>{receipt.result.reason_codes.join("、")}</p> : null}
    {receipt?.error_message && <p role="alert">{receipt.error_message}</p>}
    {receipt?.result?.price_research && <PriceResearchView value={receipt.result.price_research} />}
    {receipt?.result?.price_map?.status === "ready" && <details><summary>Price Map 價格區間 · {receipt.result.price_map.currency}</summary>
      <p>基準日 {receipt.result.price_map.basis_date} · 參考價 {receipt.result.price_map.reference_price}</p>
      <div className={styles.tableScroll}><table><thead><tr><th>區間</th><th>下緣</th><th>上緣</th><th>證據數</th></tr></thead><tbody>
        {receipt.result.price_map.zones.map((zone, i) => <tr key={i}><td>{zone.side === "support" ? "支撐" : "壓力"}</td>
          <td>{zone.lower.toFixed(4)}</td><td>{zone.upper.toFixed(4)}</td><td>{zone.evidence_count}</td></tr>)}
      </tbody></table></div></details>}
    <div className={styles.actions}>
      {!receipt && !historical && <button disabled={busy} onClick={() => void start()}>{busy ? "送出中…" : "做詳細進出場分析"}</button>}
      <button disabled={busy} onClick={() => setRefresh(value => value + 1)}>重新讀取分析狀態</button>
      {receipt?.result?.proposal_refs?.map(ref => <button key={ref.creation_id} onClick={() => onOpen(ref.creation_id)}>查看程式提名</button>)}
    </div>
    {error && <p className={styles.error} role="alert">{error}</p>}
  </div>;
}
