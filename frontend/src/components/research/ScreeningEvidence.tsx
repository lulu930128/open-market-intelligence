import type { ScreeningSignal } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";

export const screeningFamilies = { reversal: "左側反轉", volume: "異常爆量", range: "區間整理出方向" };
export const screeningStates = { watching: "整理觀察中", triggered: "觀察條件成立", confirmed: "方向已確認",
  retest_held: "回測守住", invalidated: "條件失效", expired: "追蹤到期" };
const metricLabels: Record<string, string> = {
  move_pct: "累積漲跌幅（%）", deviation_atr: "均線偏離（ATR）", atr: "ATR", structure_price: "已確認結構價位",
  distance_atr: "距結構（ATR）", close: "收盤價", rvol: "相對成交量（倍）", baseline_volume: "前 N 日均量（股）",
  volume: "當日成交量（股）", close_fraction: "收盤位置（0～1）", high: "當日最高", low: "當日最低",
  breakout_level: "突破參考價", upper: "區間上緣", lower: "區間下緣", width_atr: "區間寬度（ATR）",
  upper_touches: "上緣觸及次數", lower_touches: "下緣觸及次數", breakout_distance_atr: "突破距離（ATR）",
  alternating_touches: "上下緣交替次數", event_age_sessions: "事件追蹤天數", event_direction: "事件原始方向",
  entry_mode: "入場模式", confirmation_level: "收復確認參考價",
};
const modes: Record<string, string> = { structure_probe: "結構附近試單", reclaim: "價格收復確認", breakout: "價格突破", retest: "突破後回測" };

export default function ScreeningEvidence({ signal, proposal = false }: { signal: ScreeningSignal; proposal?: boolean }) {
  return <div>
    <p><strong>{screeningFamilies[signal.family]} · {signal.label}</strong> · {screeningStates[signal.state]}</p>
    <p>參考結構 {signal.anchor_start} ～ {signal.anchor_end}{signal.trigger_date ? `；觸發日 ${signal.trigger_date}` : ""}</p>
    <p>{proposal ? "已保存研究方案；目前是否仍有效，另由下方監看判斷。" : signal.plan_ready ? "可進一步檢查進場、結構停損與 R；尚未代表交易方案合格。" : "目前保留為觀察，尚未形成可分析的方向與進場條件。"}</p>
    <dl className={styles.metrics}>{Object.entries(signal.metrics).map(([key, value]) => <div key={key}>
      <dt>{metricLabels[key] ?? key}</dt><dd>{value === null ? "未提供" : typeof value === "number"
        ? value.toLocaleString("zh-TW", { maximumFractionDigits: 4 }) : modes[value] ?? value}</dd>
    </div>)}</dl>
    {signal.counter_evidence.map(reason => <p key={reason} className={styles.caveat}>{reason}</p>)}
    <details><summary>事件與參數版本</summary><p className={styles.muted}>同一事件跨日保留此識別碼，每筆觀察各自保存當日證據。</p>
      <pre>{JSON.stringify({ event_id: signal.event_id, settings_revision: signal.settings_revision, reason_codes: signal.reason_codes }, null, 2)}</pre></details>
  </div>;
}
