"use client";

import { useEffect, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import { researchCategories } from "./ScreeningEvidence";
import styles from "./ResearchCandidates.module.css";

const SETTINGS = "/api/settings/observation-screening/fixed-stocks";
const HISTORY = "/api/research/trade-proposals/fixed-postclose";
type Stock = { stock_id: string; enabled: boolean };
type Roster = { revision: string; stocks: Stock[]; stock_names?: Record<string, string | null> };
type Row = { stock_id: string; stock_name?: string; basis: string; status: string; attempts: number;
  direction_summary?: Record<string, string[]>; last_probe?: string; latest_preparation?: object;
  cutoff?: string; next_check?: string; reason_codes?: string[]; report?: Report | null };
type Result = { basis: string | null; session_recorded: boolean | null; items: Row[]; has_more: boolean;
  session?: { enabled_stock_ids: string[]; status_counts: Record<string, number> } | null };
type Ref = { creation_id: string; plan_ready: boolean; plan_status: string; reason_codes: string[]; analysis?: { job_status: string; status?: string;
  reason_codes: string[]; proposal_refs: { creation_id: string }[] } };
type Report = { directions: Record<string, { status: string; reason_codes: string[];
  signals: { label: string; counter_evidence: string[] }[] }>; observations: Ref[];
  timeframes?: Record<string, { decision_usable: boolean; completed?: { time?: string; [key: string]: unknown } }>;
  technical?: object; price_map?: object; qualification?: object; institutional?: object; fundamentals?: object;
  events?: object; preparation?: object; source_refs?: string[]; source_ref_count?: number;
  input_revision?: number; policy_revision?: string; read_scope?: object; context?: object; read_errors?: object };
const labels: Record<string, string> = { NO_SETUP: "無合格方案", DATA_BLOCKED: "資料待補", OBSERVED: "有研究觀察",
  PENDING: "待研究", WAIT_ANALYSIS: "待進出場分析", SETUP: "有條件研究方案", PAUSED: "已停用", DISABLED: "策略已停用", volume_anomaly: "異常爆量", accumulation_launch: "蓄勢放量",
  daily: "日線", weekly: "週線", monthly: "月線", QUALIFICATION_BLOCKED: "交易研究資格受限",
  AUTOMATIC_ANALYSIS_DISABLED: "已停用自動方案分析", AWAITING_ANALYSIS: "待方案分析", ...researchCategories };
const message = (err: unknown) => err instanceof Error ? err.message : String(err);

function checkedRoster(data: Roster) {
  if (!data || typeof data.revision !== "string" || !Array.isArray(data.stocks) ||
    data.stocks.some(s => !s || typeof s.stock_id !== "string" || typeof s.enabled !== "boolean")) {
    throw new Error("後端未提供有效的固定名單。");
  }
  return data;
}

function checkedHistory(data: Result) {
  if (!data || !Array.isArray(data.items) || typeof data.has_more !== "boolean" ||
    (data.session && (!Array.isArray(data.session.enabled_stock_ids) || !data.session.status_counts)) ||
    data.items.some(row => !row || typeof row.stock_id !== "string" || typeof row.basis !== "string" || typeof row.status !== "string")) {
    throw new Error("後端未提供有效的固定股研究紀錄。");
  }
  return data;
}

function Evidence({ report, open }: { report: Report; open: (id: string) => void }) {
  return <>
    <ul>{Object.entries(report.directions).map(([key, row]) => <li key={key}>
      <strong>{labels[key] ?? key}</strong> · {labels[row.status] ?? row.status} · {row.reason_codes.join("、")}
      {row.signals.map((signal, i) => <div key={i}>{signal.label} {signal.counter_evidence?.join("、")}</div>)}
    </li>)}</ul>
    {Object.entries(report.timeframes ?? {}).map(([key, frame]) => <details key={key}>
      <summary>{labels[key] ?? key} · {frame.completed?.time ?? "缺少完成資料"} · {frame.decision_usable ? "合格" : "受限"}</summary>
      <dl className={styles.metrics}>{Object.entries({ ma: "均線", macd: "MACD", rsi: "RSI", adx: "ADX / DMI",
        atr: "ATR", volume_ma: "均量", support_resistance: "支撐／壓力" }).map(([field, label]) => {
        const values = frame.completed?.[field];
        return <div key={field}><dt>{label}</dt><dd>{values && typeof values === "object" ?
          Object.entries(values).map(([method, v]) => `${method} ${v ?? "缺值"}`).join(" · ") || "缺值" : "缺值"}</dd></div>;
      })}</dl></details>)}
    {report.observations.map(ref => <div key={ref.creation_id}>
      <button type="button" onClick={() => open(ref.creation_id)}>查看觀察與價格研究</button>
      {!ref.analysis && <span> {labels[ref.plan_status] ?? ref.plan_status} {ref.reason_codes?.join("、")}</span>}
      {ref.analysis && <span> {ref.analysis.job_status} · {ref.analysis.status} {ref.analysis.reason_codes.join("、")}</span>}
      {ref.analysis?.proposal_refs.map(p => <button key={p.creation_id} onClick={() => open(p.creation_id)}>查看進出場、成本與交易資格</button>)}
    </div>)}
    {Object.entries({ "技術與相對強弱": report.technical, "各週期指標": report.timeframes, "價格結構": report.price_map,
      "流動性與研究資格": report.qualification, "法人籌碼": report.institutional, "基本面": report.fundamentals,
      "事件與來源": report.events, "補件進度": report.preparation, "資料版本與來源": {
        source_refs: report.source_refs, source_ref_count: report.source_ref_count, input_revision: report.input_revision,
        policy_revision: report.policy_revision, context: report.context, read_scope: report.read_scope, read_errors: report.read_errors,
      } }).filter(([, value]) => value).map(([title, value]) =>
      <details key={title}><summary>{title}</summary><pre className={styles.fixedEvidence}>{JSON.stringify(value, null, 2)}</pre></details>)}
  </>;
}

export default function FixedPostclose({ open }: { open: (id: string) => void }) {
  const [roster, setRoster] = useState<Roster | null>(null);
  const [draft, setDraft] = useState<Stock[]>([]);
  const [symbol, setSymbol] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [settingsError, setSettingsError] = useState("");
  const [rosterReload, setRosterReload] = useState(0);
  const [basis, setBasis] = useState("");
  const [filter, setFilter] = useState("");
  const [query, setQuery] = useState({ basis: "", stock_id: "", offset: 0 });
  const [list, setList] = useState<Result | null>(null);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<Row | null>(null);
  const [detail, setDetail] = useState<Row | null>(null);
  const [detailError, setDetailError] = useState("");
  useEffect(() => {
    const ctrl = new AbortController();
    fetchJson<Roster>(SETTINGS, undefined, { signal: ctrl.signal }).then(checkedRoster).then(data => {
      if (!ctrl.signal.aborted) { setRoster(data); setDraft(data.stocks); setSettingsError(""); }
    }).catch(err => { if (!ctrl.signal.aborted) setSettingsError(message(err)); });
    return () => ctrl.abort();
  }, [rosterReload]);
  useEffect(() => {
    const ctrl = new AbortController();
    fetchJson<Result>(HISTORY, { ...(query.basis && { basis: query.basis }), ...(query.stock_id && { stock_id: query.stock_id }),
      offset: query.offset, limit: 20 }, { signal: ctrl.signal }).then(checkedHistory).then(data => {
      if (!ctrl.signal.aborted) { setList(data); setError(""); }
    }).catch(err => { if (!ctrl.signal.aborted) setError(message(err)); });
    return () => ctrl.abort();
  }, [query]);
  useEffect(() => {
    if (!selected) return;
    const ctrl = new AbortController();
    fetchJson<Result>(HISTORY, { basis: selected.basis, stock_id: selected.stock_id }, { signal: ctrl.signal })
      .then(checkedHistory).then(data => {
        if (!ctrl.signal.aborted) {
          const row = data.items[0];
          if (!row || row.basis !== selected.basis || row.stock_id !== selected.stock_id ||
            (row.report && (!row.report.directions || !Array.isArray(row.report.observations)))) throw new Error("找不到相符的逐股研究紀錄。");
          setDetail(row);
        }
      })
      .catch(err => { if (!ctrl.signal.aborted) setDetailError(message(err)); });
    return () => ctrl.abort();
  }, [selected]);
  function search(offset = 0) {
    setList(null); setError(""); setSelected(null); setDetail(null);
    setQuery(offset ? { ...query, offset } : { basis, stock_id: filter.trim(), offset: 0 });
  }
  async function save() {
    if (!roster) return;
    setSaving(true); setSettingsError(""); setNotice("");
    try {
      const saved = await requestJson<Roster>(SETTINGS, { method: "PUT", body: JSON.stringify({
        expected_revision: roster.revision, stocks: draft }) });
      const actual = checkedRoster(await fetchJson<Roster>(SETTINGS));
      setRoster(actual); setDraft(actual.stocks);
      setNotice(actual.revision === saved.revision ? "固定名單已儲存並讀回。" : "讀回時名單已再次更新，請核對。");
      search();
    } catch (err) { setSettingsError(message(err)); } finally { setSaving(false); }
  }
  return <section className={styles.panel} aria-label="盤後固定研究股"><h2>盤後固定研究股</h2>
    <details><summary>管理固定名單{roster && `（啟用 ${roster.stocks.filter(s => s.enabled).length} 檔）`}</summary>
      <fieldset disabled={saving || !roster}><legend>研究標的</legend>
        {draft.map((s, i) => <div key={s.stock_id} className={styles.toolbar}><label>
          <input type="checkbox" checked={s.enabled} onChange={e => setDraft(draft.map((r, n) => n === i ? { ...r, enabled: e.target.checked } : r))} /> {s.stock_id} {roster?.stock_names?.[s.stock_id]}
        </label><button type="button" onClick={() => setDraft(draft.filter(row => row.stock_id !== s.stock_id))}>移除 {s.stock_id}</button></div>)}
        <form onSubmit={e => { e.preventDefault(); if (!draft.some(s => s.stock_id === symbol)) setDraft([...draft, { stock_id: symbol, enabled: true }]); setSymbol(""); }}>
          <label>新增股票代號 <input value={symbol} required pattern="[0-9]{4}" onChange={e => setSymbol(e.target.value)} /></label>
          <button>加入名單</button></form>
        <button type="button" onClick={save}>儲存名單</button>
      </fieldset><button type="button" disabled={saving} onClick={() => { setNotice(""); setRosterReload(n => n + 1); }}>重新讀取設定</button>
      {settingsError && <p role="alert">{settingsError}</p>}{notice && <p role="status">{notice}</p>}
    </details>
    <form className={styles.toolbar} onSubmit={e => { e.preventDefault(); search(); }}>
      <label>交易日 <input type="date" value={basis} onChange={e => setBasis(e.target.value)} /></label>
      <label>按股查詢 <input value={filter} pattern="[0-9]{4}" placeholder="股票代號" onChange={e => setFilter(e.target.value)} /></label>
      <button>查詢研究紀錄</button>
    </form>
    {error ? <p role="alert">{error}</p> : !list ? <p>讀取研究紀錄中…</p> : <>
      {list.basis && <p>交易日 {list.basis}{list.session && ` · 啟用 ${list.session.enabled_stock_ids.length} 檔　${Object.entries(
        list.session.status_counts).map(([status, count]) => `${labels[status] ?? status} ${count}`).join("　")}`}</p>}
      {!list.items.length && <p>{list.session_recorded ? "這個交易日沒有符合條件的固定股紀錄。" : "尚無此範圍的盤後研究紀錄。"}</p>}
      <ul>{list.items.map(row => <li key={row.basis + row.stock_id}>
        <button onClick={() => { setSelected({ ...row }); setDetail(null); setDetailError(""); }}>
          {row.stock_id} {row.stock_name ?? roster?.stock_names?.[row.stock_id]} · {labels[row.status] ?? row.status}</button> {row.basis}
          {row.direction_summary?.OBSERVED?.length ? ` · ${row.direction_summary.OBSERVED.map(k => labels[k] ?? k).join("、")}` : ""}
          {row.reason_codes?.length ? ` · ${row.reason_codes[0]}` : ""}
      </li>)}</ul>
      {query.offset > 0 && <button onClick={() => { setList(null); setSelected(null); setQuery({ ...query, offset: Math.max(0, query.offset - 20) }); }}>上一頁</button>}
      {list.has_more && <button onClick={() => search(query.offset + 20)}>下一頁</button>}
    </>}
    {selected && <article><h3>{selected.stock_id} {selected.basis}</h3>{detailError ? <p role="alert">{detailError}</p> :
      !detail ? <p>讀取中…</p> : <><p>已嘗試 {detail.attempts} 次 · 資料截止 {detail.cutoff ?? "待研究"}
        {detail.next_check && ` · 下次可檢查 ${detail.next_check}`}</p>
        {!!detail.reason_codes?.length && <p>{detail.reason_codes.join("、")}</p>}
        {detail.last_probe && <details><summary>最近補件檢查 {detail.last_probe}</summary>
          <pre className={styles.fixedEvidence}>{JSON.stringify(detail.latest_preparation, null, 2)}</pre></details>}
        {detail.report && <Evidence report={detail.report} open={open} />}</>}</article>}
  </section>;
}
