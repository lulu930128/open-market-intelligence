import styles from "./ResearchCandidates.module.css";

export const preparationFields = ["near_fraction", "minimum_range_atr", "minimum_breakout_rvol", "strong_close_fraction", "compression_ratio"] as const;
export type RightPreparationSettings = Record<typeof preparationFields[number], number>;
export type DirectionSettings = { version: number; trend_enabled: boolean; trend_plan: Record<string, number>; preparation: RightPreparationSettings; [key: string]: number | boolean | Record<string, number> | null | undefined };
const labels: Record<string, string> = {
  trend_lookback: "右側突破回看天數", trend_slope_sessions: "均線斜率回看天數",
  trend_breakout_margin_atr: "右側突破緩衝（ATR）", trend_structure_distance_atr: "右側距結構上限（ATR）",
  consolidation_volume_lookback: "整理均量回看天數", consolidation_minimum_rvol: "整理突破最低相對量（倍）",
  consolidation_close_fraction: "整理突破強勢收盤位置（0～1）", stop_buffer_atr: "結構外停損緩衝（ATR）",
  minimum_stop_atr: "總停損距離下限（ATR）", maximum_stop_atr: "總停損距離上限（ATR）",
  minimum_target_atr: "第一目標距離下限（ATR）", minimum_first_target_rr: "第一目標最低毛 R",
  first_target_fraction: "第一段股數比例（0～1）", maximum_chase_atr: "最大追價距離（ATR）",
  near_fraction: "近觸發門檻（區間寬度比例）", minimum_range_atr: "可靠區間最小寬度（前日 ATR）",
  minimum_breakout_rvol: "右側確認最低 RVOL20", strong_close_fraction: "多方最低 CLV（空方對稱）", compression_ratio: "波幅收斂比例",
};
export default function ScreeningDirectionSettings({ value, busy, onChange }: {
  value: DirectionSettings; busy: boolean;
  onChange: (value: DirectionSettings) => void;
}) {
  return <section aria-label="七向研究分類設定"><h3>七向研究分類</h3>
    <p className={styles.muted}>左側多空、右側多空、整理帶量多空與未定。分類不代表持倉或交易許可；異常爆量保留為獨立特殊事件。整理 C3 僅供觀察，不建立交易方案。</p>
    {value && <><label className={styles.check}><input disabled={busy} type="checkbox" checked={value.trend_enabled}
      onChange={event => onChange({ ...value, trend_enabled: event.target.checked })} />啟用右側趨勢研究</label>
      <p className={styles.muted}>右側在突破前保留有方向的盤後研究，以區間寬度距離排序；正式確認須完成收盤越界、RVOL20 與 CLV。數值為可調研究起點，尚非最佳化結論。</p>
      <fieldset><legend>右側盤後預備</legend><div className={styles.editGrid}>{Object.entries(value.preparation).map(([key, amount]) =>
        <label key={key}>{labels[key] ?? key}<input required disabled={busy} type="number" min="0" step="any" value={amount}
          onChange={event => onChange({ ...value, preparation: { ...(value.preparation), [key]: Number(event.target.value) } })} /></label>)}</div></fieldset>
      <div className={styles.editGrid}>{Object.entries(value).filter(([key, item]) => key !== "version" && typeof item === "number").map(([key, item]) =>
        <label key={key}>{labels[key] ?? key}<input required disabled={busy} type="number" min="0" step="any" value={Number(item)}
          onChange={event => onChange({ ...value, [key]: Number(event.target.value) })} /></label>)}</div>
      <fieldset><legend>右側方案品質</legend><div className={styles.editGrid}>{Object.entries(value.trend_plan).map(([key, amount]) =>
        <label key={key}>{labels[key] ?? key}<input required disabled={busy} type="number" min="0" step="any" value={amount}
          onChange={event => onChange({ ...value, trend_plan: { ...value.trend_plan, [key]: Number(event.target.value) } })} /></label>)}</div></fieldset>
    </>}
  </section>;
}
