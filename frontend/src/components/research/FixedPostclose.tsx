"use client";

import { useEffect, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import { researchCategories } from "./ScreeningEvidence";
import styles from "./ResearchCandidates.module.css";

const SETTINGS = "/api/settings/observation-screening/fixed-stocks";
const HISTORY = "/api/research/trade-proposals/fixed-postclose";
type Stock = { stock_id: string; enabled: boolean };
type Roster = { market?: string; effective_date?: string; revision: string; stocks: Stock[]; stock_names?: Record<string, string | null> };
type Row = { stock_id: string; stock_name?: string; basis: string; status: string; attempts: number;
  direction_summary?: Record<string, string[]>; last_probe?: string; latest_preparation?: object;
  cutoff?: string; next_check?: string; reason_codes?: string[]; report?: Report | null };
type Result = { market?: string; basis: string | null; session_recorded: boolean | null; items: Row[]; has_more: boolean;
  session?: { enabled_stock_ids: string[]; status_counts: Record<string, number> } | null };
type Analysis = { creation_id?: string; research_warnings?: string[]; job_status: string; status?: string;
  reason_codes: string[]; proposal_refs?: { creation_id: string }[]; historical_refs?: { creation_id: string }[] };
type Ref = { research_warnings?: string[]; creation_id: string; plan_ready: boolean; plan_status: string; reason_codes: string[]; analysis?: Analysis };
type Report = { directions: Record<string, { status: string; reason_codes: string[];
  counter_evidence?: string[]; reassessment?: string; strategy?: { entry_price: number; stop_price: number; targets: { price: number }[] }; signals: { label: string; counter_evidence: string[] }[] }>; observations: Ref[];
  program_leaf_outcomes?: Analysis[]; research_warnings?: string[];
  timeframes?: Record<string, { decision_usable: boolean; completed?: { time?: string; [key: string]: unknown } }>;
  technical?: object; price_map?: object; qualification?: object; institutional?: object; fundamentals?: object;
  events?: object; preparation?: object; source_refs?: string[]; source_ref_count?: number;
  input_revision?: number; policy_revision?: string; read_scope?: object; context?: object; read_errors?: object };
const labels: Record<string, string> = { NO_SETUP: "無合格方案", DATA_BLOCKED: "資料待補", OBSERVED: "有研究觀察",
  DATA_UNAVAILABLE: "資料不可取得", long: "多方", short: "空方",
  PENDING: "待研究", WAIT_ANALYSIS: "待進出場分析", SETUP: "有條件研究方案", PAUSED: "已停用", DISABLED: "策略已停用", volume_anomaly: "異常爆量", accumulation_launch: "蓄勢放量",
  daily: "日線", weekly: "週線", monthly: "月線", QUALIFICATION_BLOCKED: "交易研究資格受限",
  AUTOMATIC_ANALYSIS_DISABLED: "已停用自動方案分析", AWAITING_ANALYSIS: "待方案分析", ...researchCategories };
const reasonLabels: Record<string, string> = {
  NO_QUALIFIED_TRADE_SETUP: "尚無合格交易方案",
  QUALIFICATION_BLOCKED: "交易研究資格受限",
  AUTOMATIC_ANALYSIS_DISABLED: "已停用自動方案分析",
  AWAITING_ANALYSIS: "待方案分析",
};
const message = (err: unknown) => err instanceof Error ? err.message : String(err);

function checkedRoster(data: Roster, market: string) {
  if (market === "US" && data?.market !== market) throw new Error("後端未確認美股固定名單，請核對服務版本。");
  if (!data || typeof data.revision !== "string" || !Array.isArray(data.stocks) ||
    data.stocks.some(s => !s || typeof s.stock_id !== "string" || typeof s.enabled !== "boolean")) {
    throw new Error("後端未提供有效的固定名單。");
  }
  return data;
}

function checkedHistory(data: Result, market: string) {
  if (market === "US" && data?.market !== market) throw new Error("後端未確認美股研究紀錄，請核對服務版本。");
  if (!data || !Array.isArray(data.items) || typeof data.has_more !== "boolean" ||
    (data.session && (!Array.isArray(data.session.enabled_stock_ids) || !data.session.status_counts)) ||
    data.items.some(row => !row || typeof row.stock_id !== "string" || typeof row.basis !== "string" || typeof row.status !== "string")) {
    throw new Error("後端未提供有效的固定股研究紀錄。");
  }
  return data;
}

function ResearchWarnings({ report }: { report: Report }) {
  const warnings = new Set([...(report.research_warnings ?? []), ...report.observations.flatMap(ref =>
    [...(ref.research_warnings ?? []), ...(ref.analysis?.research_warnings ?? [])])]);
  return Array.from(warnings, warning => <p key={warning} className={styles.caveat}><strong>{warning}</strong></p>);
}

function Evidence({ report, open }: { report: Report; open: (id: string) => void }) {
  const direct = new Set(report.observations.map(ref => ref.creation_id));
  const outcome = (analysis: Analysis) => <>
    <span> {analysis.job_status} · {analysis.status} {analysis.reason_codes.join("、")}</span>
    {analysis.proposal_refs?.map(p => <button key={p.creation_id} onClick={() => open(p.creation_id)}>查看進出場、成本與交易資格</button>)}
    {analysis.historical_refs?.map(p => <button key={p.creation_id} onClick={() => open(p.creation_id)}>查看歷史研究方案</button>)}
  </>;
  return <>
    <ul>{Object.entries(report.directions).map(([key, row]) => <li key={key}>
      <strong>{labels[key] ?? key}</strong> · {labels[row.status] ?? row.status} · {row.reason_codes.join("、")}
      {row.counter_evidence?.map(value => <div key={value}>反證 · {value}</div>)}
      {row.reassessment && <div>{row.reassessment}</div>}
      {row.strategy && <div>條件進場 USD {row.strategy.entry_price} · 失效 {row.strategy.stop_price} · 目標 {row.strategy.targets.map(t => t.price).join("、")}</div>}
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
      {ref.analysis && outcome(ref.analysis)}
    </div>)}
    {report.program_leaf_outcomes?.filter(a => a.creation_id && !direct.has(a.creation_id)).map(a =>
      <div key={a.creation_id}>{outcome(a)}</div>)}
    {Object.entries({ "技術與相對強弱": report.technical, "各週期指標": report.timeframes, "價格結構": report.price_map,
      "流動性與研究資格": report.qualification, "法人籌碼": report.institutional, "基本面": report.fundamentals,
      "事件與來源": report.events, "補件進度": report.preparation, "資料版本與來源": {
        source_refs: report.source_refs, source_ref_count: report.source_ref_count, input_revision: report.input_revision,
        policy_revision: report.policy_revision, context: report.context, read_scope: report.read_scope, read_errors: report.read_errors,
      } }).filter(([, value]) => value).map(([title, value]) =>
      <details key={title}><summary>{title}</summary><pre className={styles.fixedEvidence}>{JSON.stringify(value, null, 2)}</pre></details>)}
  </>;
}

export default function FixedPostclose({ market, open, onRosterSaved }: { market: "TW" | "US"; open: (id: string) => void; onRosterSaved: () => void }) {
  const settingsPath = market === "US" ? SETTINGS + "?market=US" : SETTINGS;
  const symbolPattern = market === "US" ? "[A-Z][A-Z0-9.$\\-]{0,31}" : "[0-9]{4}";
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
    fetchJson<Roster>(settingsPath, undefined, { signal: ctrl.signal }).then(data => checkedRoster(data, market)).then(data => {
      if (!ctrl.signal.aborted) { setRoster(data); setDraft(data.stocks); setSettingsError(""); }
    }).catch(err => {
      if (!ctrl.signal.aborted) { setRoster(null); setSettingsError(message(err)); }
    });
    return () => ctrl.abort();
  }, [rosterReload, settingsPath, market]);
  useEffect(() => {
    const ctrl = new AbortController();
    fetchJson<Result>(HISTORY, { ...(market === "US" && { market }), ...(query.basis && { basis: query.basis }), ...(query.stock_id && { stock_id: query.stock_id }),
      offset: query.offset, limit: 20 }, { signal: ctrl.signal }).then(data => checkedHistory(data, market)).then(data => {
      if (!ctrl.signal.aborted) { setList(data); setError(""); }
    }).catch(err => { if (!ctrl.signal.aborted) setError(message(err)); });
    return () => ctrl.abort();
  }, [query, market]);
  useEffect(() => {
    if (!selected) return;
    const ctrl = new AbortController();
    fetchJson<Result>(HISTORY, { ...(market === "US" && { market }), basis: selected.basis, stock_id: selected.stock_id }, { signal: ctrl.signal })
      .then(data => checkedHistory(data, market)).then(data => {
        if (!ctrl.signal.aborted) {
          const row = data.items[0];
          if (!row || row.basis !== selected.basis || row.stock_id !== selected.stock_id ||
            (row.report && (!row.report.directions || !Array.isArray(row.report.observations)))) throw new Error("找不到相符的逐股研究紀錄。");
          setDetail(row);
        }
      })
      .catch(err => { if (!ctrl.signal.aborted) setDetailError(message(err)); });
    return () => ctrl.abort();
  }, [selected, market]);
  function search(offset = 0) {
    setList(null); setError(""); setSelected(null); setDetail(null);
    setQuery(offset ? { ...query, offset } : { basis, stock_id: filter.trim(), offset: 0 });
  }
  function moveStock(index: number, offset: number) {
    const moved = [...draft];
    const target = index + offset;
    [moved[index], moved[target]] = [moved[target], moved[index]];
    setDraft(moved);
  }
  async function save() {
    if (!roster) return;
    setSaving(true); setSettingsError(""); setNotice("");
    try {
      const saved = checkedRoster(await requestJson<Roster>(settingsPath, { method: "PUT", body: JSON.stringify({
        ...(market === "US" && { market }), expected_revision: roster.revision, stocks: draft }) }), market);
      onRosterSaved();
      const actual = checkedRoster(await fetchJson<Roster>(settingsPath), market);
      setRoster(actual); setDraft(actual.stocks);
      setNotice(actual.revision === saved.revision ? "固定名單已儲存並讀回。" : "讀回時名單已再次更新，請核對。");
      search();
    } catch (err) { setSettingsError(message(err)); } finally { setSaving(false); }
  }
  return <details className={styles.panel}><summary>{market === "US" ? "美股固定名單與盤後研究" : "自選股名單管理與盤後研究診斷"}</summary>
    <details><summary>管理固定名單{roster && `（啟用 ${roster.stocks.filter(s => s.enabled).length} 檔）`}</summary>
      {roster?.effective_date && <p>名單生效日 {roster.effective_date}（紐約交易日）</p>}
      <fieldset disabled={saving || !roster}><legend>研究標的</legend>
        {draft.map((s, i) => <div key={s.stock_id} className={styles.toolbar}><label>
          <input type="checkbox" checked={s.enabled} onChange={e => setDraft(draft.map((r, n) => n === i ? { ...r, enabled: e.target.checked } : r))} /> {s.stock_id} {roster?.stock_names?.[s.stock_id]}
        </label>{market === "US" && <>
          <button type="button" aria-label={`上移 ${s.stock_id}`} disabled={i === 0} onClick={() => moveStock(i, -1)}>上移</button>
          <button type="button" aria-label={`下移 ${s.stock_id}`} disabled={i === draft.length - 1} onClick={() => moveStock(i, 1)}>下移</button>
        </>}<button type="button" onClick={() => setDraft(draft.filter(row => row.stock_id !== s.stock_id))}>移除 {s.stock_id}</button></div>)}
        <form onSubmit={e => { e.preventDefault(); if (!draft.some(s => s.stock_id === symbol)) setDraft([...draft, { stock_id: symbol, enabled: true }]); setSymbol(""); }}>
          <label>新增股票代號 <input value={symbol} required pattern={symbolPattern} onChange={e => setSymbol(e.target.value.toUpperCase())} /></label>
          <button>加入名單</button></form>
        <button type="button" onClick={save}>儲存名單</button>
      </fieldset><button type="button" disabled={saving} onClick={() => { setNotice(""); setRosterReload(n => n + 1); }}>重新讀取設定</button>
      {settingsError && <p role="alert">{settingsError}</p>}{notice && <p role="status">{notice}</p>}
    </details>
    <form className={styles.toolbar} onSubmit={e => { e.preventDefault(); search(); }}>
      <label>交易日 <input type="date" value={basis} onChange={e => setBasis(e.target.value)} /></label>
      <label>按股查詢 <input value={filter} pattern={symbolPattern} placeholder="股票代號" onChange={e => setFilter(e.target.value.toUpperCase())} /></label>
      <button>查詢研究紀錄</button>
    </form>
    {error ? <p role="alert">{error}</p> : !list ? <p>讀取研究紀錄中…</p> : <>
      <div className={styles.fixedSummary}>
        {list.basis && <strong>交易日 {list.basis}</strong>}
        {list.session && <span>啟用 {list.session.enabled_stock_ids.length} 檔</span>}
        {list.session && Object.entries(list.session.status_counts).map(([status, count]) =>
          <span key={status}>{labels[status] ?? status} <strong>{count}</strong></span>)}
      </div>
      {!list.items.length && <p>{list.session_recorded ? "這個交易日沒有符合條件的固定股紀錄。" : "尚無此範圍的盤後研究紀錄。"}</p>}
      <ul className={styles.fixedGrid} aria-label="固定股研究紀錄">{list.items.map(row => {
        const name = row.stock_name || roster?.stock_names?.[row.stock_id];
        const reason = row.reason_codes?.[0];
        const active = selected?.stock_id === row.stock_id && selected.basis === row.basis;
        return <li key={row.basis + row.stock_id}>
          <button type="button" className={styles.fixedStock} aria-pressed={active}
            aria-controls={selected ? "fixed-research-detail" : undefined}
            onClick={() => { setSelected({ ...row }); setDetail(null); setDetailError(""); }}>
            <span className={styles.fixedStockHeading}>
              <span className={styles.fixedIdentity}><strong>{name || row.stock_id}</strong>
                {name && <span className={styles.symbol}>{row.stock_id}</span>}</span>
              <span className={styles.badge} data-tone={row.status === "DATA_BLOCKED" ? "warning" : row.status === "SETUP" ? "info" : undefined}>
                {labels[row.status] ?? row.status}</span>
            </span>
            {!!row.direction_summary?.OBSERVED?.length && <span className={styles.fixedDirections}>
              {row.direction_summary.OBSERVED.map(key => labels[key] ?? key).join("、")}</span>}
            {(!list.basis || row.basis !== list.basis) && <span className={styles.fixedDate}>交易日 {row.basis}</span>}
            {reason && !(reason === "NO_QUALIFIED_TRADE_SETUP" && row.status === "NO_SETUP") &&
              <span className={styles.fixedReason}>{reasonLabels[reason] ?? "另有研究限制，查看詳細原因"}</span>}
          </button>
        </li>;
      })}</ul>
      {query.offset > 0 && <button onClick={() => { setList(null); setSelected(null); setQuery({ ...query, offset: Math.max(0, query.offset - 20) }); }}>上一頁</button>}
      {list.has_more && <button onClick={() => search(query.offset + 20)}>下一頁</button>}
    </>}
    {selected && <article id="fixed-research-detail" className={styles.fixedDetail}>
      <h3>{selected.stock_name || roster?.stock_names?.[selected.stock_id] || selected.stock_id}
        {(selected.stock_name || roster?.stock_names?.[selected.stock_id]) && <span className={styles.symbol}> {selected.stock_id}</span>}</h3>
      <p className={styles.identityMeta}>交易日 {selected.basis}</p>{detailError ? <p role="alert">{detailError}</p> :
      !detail ? <p>讀取中…</p> : <>{detail.report && <ResearchWarnings report={detail.report} />}<p>已嘗試 {detail.attempts} 次 · 資料截止 {detail.cutoff ?? "待研究"}
        {detail.next_check && ` · 下次可檢查 ${detail.next_check}`}</p>
        {!!detail.reason_codes?.length && <details><summary>詳細原因（{detail.reason_codes.length}）</summary>
          <ul>{detail.reason_codes.map(reason => <li key={reason}>{reasonLabels[reason] && <>{reasonLabels[reason]} · </>}<code>{reason}</code></li>)}</ul>
        </details>}
        {detail.last_probe && <details><summary>最近補件檢查 {detail.last_probe}</summary>
          <pre className={styles.fixedEvidence}>{JSON.stringify(detail.latest_preparation, null, 2)}</pre></details>}
        {detail.report && <Evidence report={detail.report} open={open} />}</>}</article>}
  </details>;
}
