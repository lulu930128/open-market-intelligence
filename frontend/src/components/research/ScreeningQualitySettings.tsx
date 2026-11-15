import styles from "./ResearchCandidates.module.css";

export type ScreeningQuality = Record<string, number | string | null | Record<string, number>>;
const labels: Record<string, string> = {
  reversal_entry_mode: "左側進場模式", structure_maximum_age_sessions: "結構最大年齡（交易日）",
  reclaim_margin_atr: "收復確認緩衝（ATR）", volume_entry_mode: "爆量進場模式",
  volume_followup_sessions: "爆量事件追蹤天數", volume_breakout_margin_atr: "爆量突破緩衝（ATR）",
  range_entry_mode: "區間進場模式", range_minimum_alternations: "上下緣最低交替次數",
  reversal_plan: "左側方案品質", volume_plan: "爆量方案品質", range_plan: "區間方案品質",
  stop_buffer_atr: "結構外停損緩衝（ATR）", minimum_stop_atr: "總停損距離下限（ATR）",
  maximum_stop_atr: "總停損距離上限（ATR）", minimum_target_atr: "第一目標距離下限（ATR）",
  minimum_first_target_rr: "第一目標最低毛 R", first_target_fraction: "第一段股數比例（0～1）",
  maximum_chase_atr: "最大追價距離（ATR）", after_first_target: "第一段後的保護",
  trailing_atr: "第一段後追蹤距離（ATR；留空停用）", time_exit_sessions: "時間退出（交易日；留空不強制退出）",
  maximum_turnover_participation: "常態成交金額容量比例（0～1）", liquidity_lookback: "常態流動性回看天數",
};
const options: Record<string, [string, string][]> = {
  reversal_entry_mode: [["structure_probe", "結構附近試單"], ["reclaim", "價格收復確認"]],
  volume_entry_mode: [["breakout", "價格突破"], ["retest", "突破後回測"]],
  range_entry_mode: [["breakout", "價格突破"], ["retest", "突破後回測"]],
  after_first_target: [["original", "維持原停損"], ["breakeven", "移至進場價（未含成本）"]],
};

export default function ScreeningQualitySettings({ value, defaults, busy, onChange }: {
  value?: ScreeningQuality | null; defaults: ScreeningQuality | null; busy: boolean;
  onChange: (value: ScreeningQuality | null) => void;
}) {
  function numeric(key: string, amount: number | null, group?: string) {
    if (!value) return;
    onChange(group ? { ...value, [group]: { ...(value[group] as Record<string, number>), [key]: amount as number } }
      : { ...value, [key]: amount });
  }
  return <section aria-label="中線方案品質規則">
    <h3>中線方案品質規則</h3>
    <label className={styles.check}><input type="checkbox" disabled={busy || !defaults} checked={!!value}
      onChange={event => onChange(event.target.checked ? structuredClone(defaults) : null)} />啟用品質規則 v2</label>
    <p className={styles.muted}>只影響新評估，舊紀錄保留原規則。起始參數尚未經績效驗證；目標不足或波動空間不合理時保留觀察。</p>
    {!defaults && !value && <p className={styles.muted}>後端尚未提供新版參數，原設定仍可使用。</p>}
    {value && <>
      <div className={styles.editGrid}>{Object.entries(value).filter(([key, item]) => key !== "version" && (item === null || typeof item !== "object")).map(([key, item]) =>
        <label key={key}>{labels[key] ?? key}{options[key] ?
          <select disabled={busy} value={String(item)} onChange={event => onChange({ ...value, [key]: event.target.value })}>
            {options[key].map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select> :
          <input disabled={busy} type="number" min="0" step="any" required={!["trailing_atr", "time_exit_sessions"].includes(key)}
            value={item === null ? "" : Number(item)} onChange={event => numeric(key, event.target.value === "" ? null : Number(event.target.value))} />}
        </label>)}</div>
      {Object.entries(value).filter(([, item]) => item !== null && typeof item === "object").map(([group, fields]) =>
        <fieldset key={group}><legend>{labels[group] ?? group}</legend><div className={styles.editGrid}>
          {Object.entries(fields as Record<string, number>).map(([key, amount]) => <label key={key}>{labels[key] ?? key}
            <input required disabled={busy} type="number" min="0" step="any" value={amount}
              onChange={event => numeric(key, Number(event.target.value), group)} /></label>)}
        </div></fieldset>)}
      <p className={styles.muted}>ATR 取方案當時的值。保護只會收緊，收盤確認的變更從下一根日 K 生效；日 K 先後不明會保留不確定。</p>
    </>}
  </section>;
}
