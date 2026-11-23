"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { fetchJson, requestJson } from "@/lib/api";
import styles from "./ResearchCandidates.module.css";
import ScreeningQualitySettings from "./ScreeningQualitySettings";
import ScreeningDirectionSettings from "./ScreeningDirectionSettings";
import AccumulationSettings, { type AccumulationConfig } from "./AccumulationSettings";
import LeftReversalSettings from "./LeftReversalSettings";
import ConsolidationSettings from "./ConsolidationSettings";
import { normalizeScreeningPolicy, type ScreeningGroup as Group, type ScreeningPolicy as Policy,
  type ScreeningSettingsResponse } from "./screeningSettingsContract";

const groups: { key: Group; title: string; description: string; fields: [string, string, number, number, number][] }[] = [
  { key: "reversal", title: "左側反轉", description: "跌深接近已確認支撐，或漲多接近已確認壓力。觀察反轉機會，尚不代表反轉成功。", fields: [
    ["structure_distance_atr", "距支撐壓力上限（ATR）", 0.1, 5, 0.1],
  ] },
  { key: "volume", title: "異常爆量", description: "比較當日成交量與前 N 日均量，均量不包含當日。爆量但尚無方向的事件也會保存。", fields: [
    ["lookback", "均量回看天數", 5, 120, 1], ["minimum_rvol", "最低相對成交量（倍）", 1.01, 20, 0.01],
    ["strong_close_fraction", "強勢收盤位置（0～1）", 0.51, 0.99, 0.01],
  ] },
  { key: "range", title: "區間整理出方向", description: "上下緣須有間隔地反覆觸及，可接受寬幅洗盤。固定原區間追蹤突破、回測、失敗與到期。", fields: [
    ["lookback", "區間建立天數", 10, 120, 1], ["minimum_touches", "每側最低觸及次數", 2, 10, 1],
    ["touch_spacing", "同側觸及最少間隔天數", 1, 20, 1], ["edge_tolerance_atr", "區間邊緣容許距離（ATR）", 0.1, 2, 0.1],
    ["minimum_width_atr", "最小區間寬度（ATR）", 0.1, 10, 0.1], ["maximum_width_atr", "最大區間寬度（ATR）", 0.1, 50, 0.1],
    ["breakout_margin_atr", "收盤突破緩衝（ATR）", 0, 3, 0.1], ["followup_sessions", "突破後追蹤天數", 1, 40, 1],
    ["maximum_age_sessions", "整理最長追蹤天數", 5, 120, 1],
  ] },
  { key: "plan", title: "詳細進出場條件", description: "各類沿用自己的進場與失效結構，再檢查兩段結構目標、風險預算與報酬風險比。未達標時保留觀察。", fields: [
    ["minimum_weighted_gross_rr", "最低加權毛報酬風險比（R）", 0, 10, 0.1],
    ["risk_budget_twd", "每筆毛風險預算（TWD）", 1, 10000000, 1],
    ["max_notional_twd", "每筆名目金額上限（TWD）", 1, 100000000, 1], ["entry_validity_sessions", "進場有效天數", 1, 20, 1],
  ] },
];

export default function ScreeningSettings() {
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [accumulationDefaults, setAccumulationDefaults] = useState<AccumulationConfig | null>(null);
  const directionDefaults = useRef<unknown>(undefined);
  const endpoint = "/api/settings/observation-screening";
  useEffect(() => {
    const controller = new AbortController();
    fetchJson<ScreeningSettingsResponse>(endpoint, undefined, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) {
        const normalized = normalizeScreeningPolicy(value.settings, value.direction_defaults);
        directionDefaults.current = value.direction_defaults;
        setPolicy(normalized);
        setAccumulationDefaults(value.accumulation_defaults ?? null);
      }
    }).catch(error => { if (!controller.signal.aborted) setError(String(error)); });
    return () => controller.abort();
  }, []);
  function change(group: Group, key: string, value: number | boolean) {
    setMessage("");
    setPolicy(current => current && ({ ...current, screening: { ...current.screening,
      [group]: { ...current.screening[group], [key]: value } } }));
  }
  async function save(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError(""); setMessage("");
    try {
      const result = await requestJson<ScreeningSettingsResponse>(endpoint, { method: "PUT", body: JSON.stringify(policy) });
      const defaults = result.direction_defaults ?? directionDefaults.current;
      const normalized = normalizeScreeningPolicy(result.settings, defaults);
      directionDefaults.current = defaults;
      setPolicy(normalized); setMessage("已保存。下一輪排程依新參數重新評估；既有觀察保留當時的參數與證據。");
    } catch (error) { setError(error instanceof Error ? error.message : "保存失敗"); }
    finally { setBusy(false); }
  }
  return <section className={styles.panel}><details><summary>盤後自動 · 研究分類設定</summary>
    <p>各方向獨立判斷，同一檔股票可以同時入選多類。天數均指完成的交易日；MA 與 ATR 週期沿用全域技術分析設定。</p>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    {!policy ? <p>{error ? "無法載入篩選設定。" : "讀取設定中…"}</p> : <form onSubmit={save} className={styles.editor}>
      <label>最低成交金額（TWD）<input required disabled={busy} type="number" min="0" max="100000000000" step="1"
        value={policy.screening.minimum_turnover_twd} onChange={event => { setMessage(""); setPolicy({ ...policy,
          screening: { ...policy.screening, minimum_turnover_twd: Number(event.target.value) } }); }} /></label>
      <ScreeningDirectionSettings value={policy.screening.directions} busy={busy}
        onChange={directions => { setMessage(""); setPolicy({ ...policy, screening: { ...policy.screening, directions } }); }} />
      <ConsolidationSettings value={policy.screening.consolidation} busy={busy}
        onChange={consolidation => { setMessage(""); setPolicy({ ...policy, screening: { ...policy.screening, consolidation } }); }} />
      <AccumulationSettings value={policy.screening.accumulation} defaults={accumulationDefaults} busy={busy}
        onChange={accumulation => { setMessage(""); setPolicy({ ...policy, screening: { ...policy.screening, accumulation } }); }} />
      <LeftReversalSettings value={policy.screening.left_reversal} busy={busy}
        onChange={left_reversal => { setMessage(""); setPolicy({ ...policy, screening: { ...policy.screening, left_reversal } }); }} />
      {groups.map(group => <section key={group.key} aria-label={group.title}>
        <h3>{group.title}</h3><p className={styles.muted}>{group.description}</p>
        {group.key !== "plan" && <label className={styles.check}><input disabled={busy} type="checkbox"
          checked={policy.screening[group.key].enabled === true} onChange={event => change(group.key, "enabled", event.target.checked)} />啟用{group.title}</label>}
        <div className={styles.editGrid}>{group.fields.map(([key, label, min, max, step]) => <label key={key}>{label}
          <input required disabled={busy} type="number" min={min} max={max} step={step} value={Number(policy.screening[group.key][key])}
            onChange={event => change(group.key, key, Number(event.target.value))} /></label>)}
          {group.key === "plan" && <>
            <label>進場股數單位<select disabled={busy} value={Number(policy.screening.plan.lot_size)} onChange={event => change("plan", "lot_size", Number(event.target.value))}>
              <option value={1000}>整張（1,000 股）</option><option value={1}>零股（1 股）</option></select></label>
            <label>研究觀察天數<select disabled={busy} value={Number(policy.screening.plan.holding_sessions)} onChange={event => change("plan", "holding_sessions", Number(event.target.value))}>
              <option value={20}>20 個交易日</option><option value={40}>40 個交易日</option></select></label>
          </>}
        </div>
      </section>)}
      <ScreeningQualitySettings value={policy.screening.quality} busy={busy}
        onChange={quality => { setMessage(""); setPolicy({ ...policy, screening: { ...policy.screening, quality } }); }} />
      <p className={styles.muted}>R 為按股數加權的毛報酬風險比；未計成本、滑價及跳空。這些是可調整的研究起始值，尚未經績效回測。</p>
      <label className={styles.check}><input type="checkbox" disabled={busy} checked={policy.automatic_analysis}
        onChange={event => { setMessage(""); setPolicy({ ...policy, automatic_analysis: event.target.checked }); }} />具備方向與結構後自動做詳細進出場分析</label>
      <button disabled={busy}>{busy ? "保存中…" : "保存研究分類設定"}</button>
      {message && <p role="status">{message}</p>}
    </form>}
  </details></section>;
}
