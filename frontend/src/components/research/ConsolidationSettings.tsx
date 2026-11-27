import styles from "./ResearchCandidates.module.css";

export type ConsolidationConfig = { version: 1; coil_width_ratio: number; coil_boundary_move_atr: number;
  contraction_range_ratio: number; contraction_volume_ratio: number; background_sessions: number; background_move_atr: number };
const fields: [keyof ConsolidationConfig, string, number, number, number][] = [
  ["coil_width_ratio", "COIL 末段／首段包絡寬度上限", .01, .99, .01],
  ["coil_boundary_move_atr", "COIL 每側最小收斂（ATR）", .01, 3, .01],
  ["contraction_range_ratio", "CONTRACTION 後半／前半波幅上限", .01, .99, .01],
  ["contraction_volume_ratio", "CONTRACTION 後半／前半均量上限", .01, .99, .01],
  ["background_sessions", "整理前背景完成日數", 5, 120, 1],
  ["background_move_atr", "背景方向參考變動（ATR）", .1, 10, .1],
];

export default function ConsolidationSettings({ value, busy, onChange }: {
  value: ConsolidationConfig; busy: boolean;
  onChange: (value: ConsolidationConfig) => void;
}) {
  return <section aria-label="整理分析器設定"><h3>整理結構與首次突破研究</h3>
    <p>BOX 不要求量縮；COIL 與 CONTRACTION 可同時成立。品質保留為證據，C3 僅供中立觀察。</p>
    <p>首次突破與回測分別研究，不要求右側均線資格；交易方案仍須通過真實結構、停損、目標與風險檢查。</p>
    {value && <div className={styles.editGrid}>{fields.map(([key, label, min, max, step]) => <label key={key}>{label}
      <input required type="number" disabled={busy} value={value[key]} min={min} max={max} step={step}
        onChange={event => onChange({ ...value, [key]: Number(event.target.value) })} /></label>)}</div>}
    <p className={styles.muted}>沿用下方整理窗口、觸邊及量價確認門檻；新參數是研究起點，尚未經績效最佳化。</p>
  </section>;
}
