import type { ScreeningSignal } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";
import AccumulationHistory from "./AccumulationHistory";
import LeftReversalEvidence, { PriceResearchView } from "./LeftReversalEvidence";
import RightTrendEvidence from "./RightTrendEvidence";
import ConsolidationEvidence, { consolidationPhases } from "./ConsolidationEvidence";

export const screeningFamilies = { reversal: "左側", trend: "右側", range: "整理突破", volume: "量價特殊事件（含異常爆量）" };
export const researchCategories = { LEFT_LONG: "左側做多", LEFT_SHORT: "左側做空", RIGHT_LONG: "右側做多", RIGHT_SHORT: "右側做空",
  CONSOLIDATION_LONG: "整理帶量突破做多", CONSOLIDATION_SHORT: "整理帶量突破做空", CONSOLIDATION_UNDECIDED: "整理方向未定" };
export const screeningStates = { watching: "研究觀察中", near_trigger: "接近區間邊界", triggered: "觀察條件成立", confirmed: "方向已確認",
  retest_held: "回測守住", invalidated: "條件失效", expired: "追蹤到期" };
const metricLabels: Record<string, string> = {
  move_pct: "累積漲跌幅（%）", deviation_atr: "均線偏離（ATR）", atr: "ATR", structure_price: "已確認結構價位",
  distance_atr: "距結構（ATR）", close: "收盤價", rvol: "相對成交量（倍）", baseline_volume: "前 N 日均量（股）",
  volume: "當日成交量（股）", close_fraction: "收盤位置（0～1）", high: "當日最高", low: "當日最低",
  breakout_level: "突破參考價", upper: "區間上緣", lower: "區間下緣", width_atr: "區間寬度（ATR）",
  upper_touches: "上緣觸及次數", lower_touches: "下緣觸及次數", breakout_distance_atr: "突破距離（ATR）",
  alternating_touches: "上下緣交替次數", event_age_sessions: "事件追蹤天數", event_direction: "事件原始方向",
  entry_mode: "入場模式", confirmation_level: "收復確認參考價",
  consolidation_rvol: "整理當日相對量（倍）", consolidation_baseline_volume: "整理前期均量（股）",
  consolidation_trigger_rvol: "有效突破日相對量（倍）", consolidation_minimum_rvol: "整理突破最低相對量（倍）",
  ma_short: "短期均線", ma_medium: "中期均線", ma_slope_atr: "中期均線變化（ATR）",
  preparation_score: "蓄勢跡象數（0～4）", width_pct: "前期波幅（%）", price_position: "前期收盤區間位置（0～1）",
  body_atr: "紅 K 實體（前日 ATR）", change_pct: "拉升日漲幅（%）", breakout: "事件日已突破（1／0）",
  launch_level: "起漲參考價（前日收盤）", latest_close: "最新完成日收盤", volume_contraction: "後半／前半均量比",
  range_contraction: "後半／前半平均波幅比", rising_lows: "低點墊高（1／0）", recovered_wicks: "下影收復次數",
  absorption: "下影承接跡象（1／0）", phase: "事件階段",
};
const modes: Record<string, string> = { structure_probe: "結構附近試單", reclaim: "價格收復確認", breakout: "價格突破", retest: "結構回測", continuation: "趨勢續強／續弱",
  preparation: "提前蓄勢觀察", launch_triggered: "第一根拉升已觸發", price_volume_confirmed: "價格與量能確認",
  upper_wick_rejection: "上影回吐", giveback: "拉升後回吐", invalidated: "失效", expired: "追蹤到期" };

const primaryMetricKeys = new Set(["close", "latest_close", "structure_price", "breakout_level", "confirmation_level",
  "upper", "lower", "launch_level", "entry_mode", "volume", "rvol"]);

export default function ScreeningEvidence({ signal, proposal = false }: { signal: ScreeningSignal; proposal?: boolean }) {
  const metrics = Object.entries(signal.metrics).filter(([key]) => !signal.consolidation || !(key in signal.consolidation.measurements));
  const primaryMetrics = metrics.filter(([key]) => primaryMetricKeys.has(key));
  const otherMetrics = metrics.filter(([key]) => !primaryMetricKeys.has(key));
  const metric = ([key, value]: [string, number | string | null]) => <div key={key}>
    <dt>{metricLabels[key] ?? key}</dt><dd data-value-kind={typeof value === "number" ? "number" : "text"}>
      {value === null ? "未提供" : typeof value === "number" ? value.toLocaleString("zh-TW", { maximumFractionDigits: 4 }) : modes[value] ?? value}</dd>
  </div>;
  return <div>
    <div className={styles.evidenceHeading}><h3>{signal.label}</h3>
      <span className={styles.badge}>{signal.event_subtype ? "蓄勢後放量啟動" : signal.research_category ? researchCategories[signal.research_category] : screeningFamilies[signal.family]}</span>
      <span className={styles.badge}>{signal.consolidation ? consolidationPhases[signal.consolidation.phase] : screeningStates[signal.state]}</span>
    </div>
    {signal.research_category === "CONSOLIDATION_UNDECIDED" && <p>整理已成立，等待有效量價突破；這是觀察類別，沒有多空交易方案。</p>}
    <p className={styles.muted}>參考結構 {signal.anchor_start} ～ {signal.anchor_end}{signal.trigger_date ? `；觸發日 ${signal.trigger_date}` : ""}</p>
    <p>{signal.event_subtype ? "特殊量價事件已保留供研究；不建立實際倉位、委託或可成交訊號。" : proposal ? "已保存研究方案；目前是否仍有效，另由下方監看判斷。" : signal.plan_ready ? "可進一步檢查進場、結構停損與 R；尚未代表交易方案合格。" : signal.right_trend ? "已有多空研究方向，等待收盤量價確認；先檢視價格情境。" : "目前保留為觀察，尚未形成可分析的方向與進場條件。"}</p>
    {signal.counter_evidence.map(reason => <p key={reason} className={styles.caveat}>{reason}</p>)}
    {!!primaryMetrics.length && <dl className={`${styles.metrics} ${styles.keyMetrics}`}>{primaryMetrics.map(metric)}</dl>}
    {!!otherMetrics.length && <details><summary>其他技術指標（{otherMetrics.length}）</summary>
      <dl className={styles.metrics}>{otherMetrics.map(metric)}</dl>
    </details>}
    {signal.event_subtype && <AccumulationHistory history={signal.event_history} />}
    {signal.reversal_evidence && <LeftReversalEvidence value={signal.reversal_evidence} />}
    {signal.right_trend && <RightTrendEvidence value={signal.right_trend} />}
    {signal.consolidation && <ConsolidationEvidence signal={signal} />}
    {!!signal.market_structure?.related_event_ids.length && <p className={styles.caveat}>與其他策略共享重疊市場結構；相關事件及突破／回測方案不可合計成獨立成功樣本。</p>}
    {signal.price_research && <section aria-label="觀察當時的價格研究"><h3>觀察當時的價格研究</h3>
      <PriceResearchView value={signal.price_research} /></section>}
    <details><summary>事件與參數版本</summary><p className={styles.muted}>同一事件跨日保留此識別碼，每筆觀察各自保存當日證據。</p>
      <pre>{JSON.stringify({ event_id: signal.event_id, settings_revision: signal.settings_revision, reason_codes: signal.reason_codes,
        market_structure: signal.market_structure }, null, 2)}</pre></details>
  </div>;
}
