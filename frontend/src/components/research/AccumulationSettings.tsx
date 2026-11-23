import styles from "./ResearchCandidates.module.css";

export type AccumulationConfig = { enabled: boolean } & Record<string, number | boolean>;
const fields: [string, string, number, number, number][] = [
  ["lookback", "前期觀察交易日", 10, 120, 1], ["maximum_width_pct", "整理最大波幅（%）", 0.1, 100, 0.1],
  ["minimum_preparation_signals", "最低蓄勢跡象數（共 4 項）", 1, 4, 1], ["contraction_ratio", "量／波幅收斂比上限", 0.01, 1, 0.01],
  ["minimum_rvol", "拉升最低量比", 1.01, 20, 0.01], ["minimum_change_pct", "最低單日漲幅（%，或實體達標）", 0.1, 30, 0.1],
  ["minimum_body_atr", "最低紅 K 實體（ATR，或漲幅達標）", 0.1, 5, 0.1], ["strong_close_fraction", "強勢收盤位置（0～1）", 0.51, 0.99, 0.01],
  ["breakout_margin_atr", "突破確認緩衝（ATR）", 0, 3, 0.1], ["followup_sessions", "事件追蹤與去重交易日", 1, 40, 1],
  ["history_sessions", "歷史本機資料回看交易日", 60, 5000, 1], ["minimum_similarity", "最低相似度（0～1）", 0, 1, 0.01],
  ["minimum_samples", "各期限最低參考樣本數", 2, 100, 1], ["giveback_fraction", "當日漲幅回吐比例", 0.01, 1, 0.01],
  ["risk_warning_rate", "歷史回吐提醒比例", 0.01, 1, 0.01],
];

export default function AccumulationSettings({ value, defaults, busy, onChange }: {
  value?: AccumulationConfig | null; defaults: AccumulationConfig | null; busy: boolean;
  onChange: (value: AccumulationConfig | null) => void;
}) {
  return <section aria-label="蓄勢後放量啟動設定"><h3>蓄勢後放量啟動 · 特殊事件</h3>
    <p>與七方向及原異常爆量並存。以低點墊高、下影收復、量縮與波幅收斂作為前期跡象；第一根強勢放量即可觀察，不要求先突破遠處壓力。</p>
    <label className={styles.check}><input type="checkbox" disabled={busy || !defaults} checked={!!value?.enabled}
      onChange={e => onChange(e.target.checked ? { ...(value ?? defaults!), enabled: true } : value ? { ...value, enabled: false } : null)} />啟用蓄勢後放量啟動</label>
    {!defaults && <p className={styles.muted}>目前 Backend 未提供此事件設定。</p>}
    {value && <div className={styles.editGrid}>{fields.map(([key, label, min, max, step]) => <label key={key}>{label}
      <input required type="number" disabled={busy || !value.enabled} min={min} max={max} step={step} value={Number(value[key])}
        onChange={e => onChange({ ...value, [key]: Number(e.target.value) })} /></label>)}</div>}
    <p className={styles.muted}>歷史回吐只附提醒，不排除候選。歷史計算只讀既有資料；缺公司行動基準或樣本不足會明示。增加回看範圍會增加候選研究成本。</p>
  </section>;
}
