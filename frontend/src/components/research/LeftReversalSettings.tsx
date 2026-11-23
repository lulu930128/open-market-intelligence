import styles from "./ResearchCandidates.module.css";

export type LeftReversalConfig = { version: 1; atr_baseline: "prior" | "median"; median_atr_sessions: number;
  history_sessions: number; minimum_samples: number; tail_probability: number; touch_tolerance_atr: number;
  rebound_atr: number; pressure_rvol: number; maximum_followup_sessions: number };
const fields: [keyof LeftReversalConfig, string, number, number, number][] = [
  ["median_atr_sessions", "前期 ATR 中位數天數", 5, 60, 1], ["history_sessions", "同期間歷史樣本窗口", 60, 350, 1],
  ["minimum_samples", "最低歷史樣本數", 20, 252, 1], ["tail_probability", "異常尾端分位（0～1）", .001, .25, .001],
  ["touch_tolerance_atr", "結構觸及容許距離（ATR）", 0, 1, .05], ["rebound_atr", "反彈檢視幅度（ATR）", .1, 5, .1],
  ["pressure_rvol", "反向量能壓力比", 1.01, 10, .01], ["maximum_followup_sessions", "最長研究追蹤完成日", 10, 120, 1],
];
export default function LeftReversalSettings({ value, busy, onChange }: {
  value: LeftReversalConfig; busy: boolean;
  onChange: (value: LeftReversalConfig) => void;
}) {
  return <section aria-label="左側自適應研究設定"><h3>左側自適應波動與反應追蹤</h3>
    <p>以 3／5／10／20 日同期間歷史分位判斷異常，再觀察已確認結構；K 棒不必全部確認。</p>
    {value && <div className={styles.editGrid}><label>波動基準<select disabled={busy} value={value.atr_baseline}
      onChange={event => onChange({ ...value, atr_baseline: event.target.value as "prior" | "median" })}>
      <option value="prior">前一完成日 ATR</option><option value="median">前期 ATR 中位數</option></select></label>
      {fields.map(([key, label, min, max, step]) => <label key={key}>{label}<input type="number" required disabled={busy}
        value={Number(value[key])} min={min} max={max} step={step} onChange={event => onChange({ ...value, [key]: Number(event.target.value) })} /></label>)}
    </div>}
    <p className={styles.muted}>3／5／10 完成日只提醒重新檢視，不強制平倉。原停損不因第二層結構而自動放寬。</p>
  </section>;
}
