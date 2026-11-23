import type { PriceResearch, ReversalEvidence, ReversalReaction } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";

const number = (value: number | null | undefined) => value == null ? "未知" : value.toLocaleString("zh-TW", { maximumFractionDigits: 4 });
const states: Record<string, string> = { pass: "符合", fail: "不符合", unknown: "未知", pending: "尚未到期", tracking: "追蹤中",
  not_touched: "尚未觸及", rebounded: "已有反彈反應", stalled: "反彈不足／停滯", invalidated: "收盤結構失效", expired: "研究追蹤到期", data_unknown: "資料不足" };
const conditions: Record<string, string> = { historical_tail: "同期間歷史尾端異常", confirmed_swing: "已確認 Swing", near_current_structure: "接近有效結構",
  prior_atr: "事件前 ATR", candle_confirmation_required: "K 棒作額外證據", structure_intact: "結構尚未失守" };
const candleLabels: Record<string, string> = { body_atr: "方向實體／前期 ATR", upper_wick_atr: "上影／前期 ATR", lower_wick_atr: "下影／前期 ATR",
  close_fraction: "收盤位置（0～1）", clv: "CLV（-1～1）", structure_response_atr: "距結構反應（ATR）", rvol: "前期均量比" };

export function ReversalReactionView({ value }: { value: ReversalReaction }) {
  return <section aria-label="左側結構反應追蹤"><h4>原結構反應 · {states[value.status] ?? value.status}</h4>
    <p>首次觸及 {value.first_touch_date ?? "尚未確認"}；其後 {number(value.completed_sessions)} 個完成日。3／5／10 日只提醒檢視，不自動平倉。</p>
    <dl className={styles.metrics}><div><dt>最大反彈 MFE（ATR）</dt><dd>{number(value.mfe_atr)}</dd></div>
      <div><dt>最新收盤反應（ATR）</dt><dd>{number(value.latest_response_atr)}</dd></div>
      <div><dt>觸及日數／再次測試次數</dt><dd>{number(value.touch_count)}／{number(value.retest_count)}</dd></div>
      <div><dt>量比／波幅比</dt><dd>{number(value.latest_rvol)}／{number(value.range_ratio)}</dd></div>
      <div><dt>收盤破位日</dt><dd>{value.close_breach_date ?? "未觀察到"}</dd></div></dl>
    <p>{Object.entries(value.checkpoints ?? {}).map(([day, state]) => `${day} 日：${states[state] ?? state}`).join("；")}</p>
    <p className={styles.muted}>MFE 自首次觸及收盤後開始計算；首根日 K 內的先後順序未知。這不是持倉報酬。</p>
    {!!value.reason_codes.length && <p className={styles.caveat}>{value.reason_codes.join("、")}</p>}
  </section>;
}

export function PriceResearchView({ value }: { value: PriceResearch }) {
  return <section aria-label="純價格結構研究"><h4>純價格結構研究</h4>
    <p>各方案在研究時分別決定價格與風險。S1／R1 失效後不會自動改用 S2／R2 停損；股數僅為預算試算，正式資格另行檢查。</p>
    {value.scenarios.map(s => <details key={`${s.scenario_id}:${s.entry_mode ?? "probe"}`} open><summary>{s.scenario_id}{s.entry_mode ? ` · ${{ breakout: "突破", retest: "回測", continuation: "延續" }[s.entry_mode]}` : ""} · {number(s.lower_bound)}～{number(s.upper_bound)} · {s.invalidated ? "研究失效" : "價格情境"}</summary>
      <dl className={styles.metrics}>{[["進場", s.entry], ["收盤失效", s.invalidation], ["硬停損", s.stop], ["每股毛風險", s.risk_per_share],
        ["理論加權毛 R", s.theoretical_weighted_gross_rr], ["預算試算股數", s.suggested_shares], ["毛風險金額", s.gross_risk_twd]].map(([label, value]) =>
        <div key={String(label)}><dt>{label}</dt><dd>{number(value as number | null)}</dd></div>)}</dl>
      <p>{s.targets.length ? s.targets.map((p, i) => `TP${i+1}：${number(p)}（${number(s.target_gross_rr[i])}R）`).join("；") : "真實結構目標未知"}</p>
      <p>{s.qualification === "qualified_geometry" ? "幾何與預算條件符合；市場／券商／成本資格尚須另查。" : "保留研究，尚非完整可試單方案。"}</p>
      {!!s.reason_codes.length && <p className={styles.caveat}>{s.reason_codes.join("、")}</p>}
      <p className={styles.muted}>來源 {s.zone_id}；證據 {s.evidence_ids.join("、")}；障礙 {s.obstacles.join("、") || "未列出"}</p>
    </details>)}
    {!!value.reason_codes.length && <p className={styles.caveat}>{value.reason_codes.join("、")}</p>}
    {value.status === "data_unknown" && <p>可用 Price Map 結構不足，價格保持未知。</p>}
  </section>;
}

export default function LeftReversalEvidence({ value }: { value: ReversalEvidence }) {
  return <section aria-label="左側自適應波動證據"><h4>個股歷史波動</h4>
    <p>ATR 當日 {number(value.atr_current)}／前日 {number(value.atr_prior)}／前期中位 {number(value.atr_median)}；當日擴張 {number(value.atr_expansion_ratio)} 倍。</p>
    <p>本次採 {value.atr_baseline_kind === "prior" ? "前日" : "前期中位"} ATR {number(value.atr_baseline)}（前收盤的 {number(value.atr_pct)}%）。</p>
    <div className={styles.tableScroll}><table><thead><tr><th>期間</th><th>報酬 %</th><th>歷史分位（0～1）</th><th>同期間標準差 %</th><th>Z</th><th>樣本數／截止</th></tr></thead><tbody>
      {value.distributions.map(d => <tr key={d.sessions}><td>{d.sessions} 日</td><td>{number(d.current_return_pct)}</td><td>{number(d.percentile)}</td>
        <td>{number(d.standard_deviation_pct)}</td><td>{number(d.z_score)}</td><td>{d.sample_count}／{d.sample_end ?? "未知"}{d.status !== "available" ? "（不足）" : ""}</td></tr>)}
    </tbody></table></div>
    <p className={styles.muted}>各期間使用同期間歷史報酬；重疊窗口不是獨立交易績效。固定 10%／1.5 ATR 保留作舊規則對照。</p>
    <dl className={styles.metrics}>{Object.entries(value.conditions).map(([key, status]) => <div key={key}><dt>{conditions[key] ?? key}</dt><dd>{states[status]}</dd></div>)}</dl>
    <details><summary>K 棒與舊門檻對照</summary><dl className={styles.metrics}>{Object.entries(value.candle).map(([key, v]) =>
      <div key={key}><dt>{candleLabels[key] ?? key}</dt><dd>{number(v)}</dd></div>)}</dl><pre>{JSON.stringify(value.benchmark, null, 2)}</pre></details>
    {value.reaction && <ReversalReactionView value={value.reaction} />}
  </section>;
}
