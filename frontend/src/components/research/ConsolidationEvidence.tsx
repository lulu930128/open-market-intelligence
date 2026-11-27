import type { ScreeningSignal } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";

export const consolidationPhases: Record<string, string> = { WATCHING: "整理觀察", BREAKOUT_ATTEMPT: "突破嘗試（尚未確認）",
  BREAKOUT_CONFIRMED: "量價突破已確認", RETEST_HELD: "回測守住", FAILED_BREAKOUT: "假突破／收盤回區間",
  INVALIDATED: "反側結構失效", EXPIRED: "追蹤到期" };
const backgrounds: Record<string, string> = { uptrend_pause: "前段上漲後整理", downtrend_pause: "前段下跌後整理", neutral: "前段無明顯方向", unknown: "前段資料未知" };
const labels: Record<string, string> = { box: "水平觸邊", coil: "上下界收斂", range_contraction: "波幅收縮",
  volume_contraction: "均量收縮", bandwidth_contraction: "BandWidth 收縮" };
const measurements: Record<string, string> = { anchor_atr: "結構基準 ATR", width_atr: "窗口寬度／ATR",
  envelope_upper: "完整窗口上緣", envelope_lower: "完整窗口下緣", upper_touches: "上緣觸及", lower_touches: "下緣觸及",
  alternating_touches: "交替觸邊", coil_width_ratio: "末段／首段包絡寬度", upper_boundary_move_atr: "上界收斂／ATR",
  lower_boundary_move_atr: "下界收斂／ATR", range_ratio: "後半／前半波幅", volume_ratio: "後半／前半均量",
  atr_ratio: "後半／前半 ATR", bandwidth_ratio: "後半／前半 BandWidth", background_move_atr: "整理前變動／ATR" };
const number = (v: number | null) => v === null ? "未知" : v.toLocaleString("zh-TW", { maximumFractionDigits: 4 });
function measurementLabel(key: string) {
  const envelope = /^envelope_(\d+)_(upper|lower)$/.exec(key);
  return measurements[key] ?? (envelope ? `第 ${envelope[1]} 段包絡${envelope[2] === "upper" ? "上緣" : "下緣"}` : key);
}

export default function ConsolidationEvidence({ signal }: { signal: ScreeningSignal }) {
  const value = signal.consolidation;
  if (!value) return null;
  return <section aria-label="整理結構證據"><h4>{value.patterns.join(" ＋ ")} · {consolidationPhases[value.phase]}</h4>
    <p>{backgrounds[value.background]}（整理前背景，非預測方向）。觀察到的越界：{value.observed_breakout_direction === 1 ? "向上" : value.observed_breakout_direction === -1 ? "向下" : "未定"}。</p>
    <p>{value.plan_eligibility === "observation_only" ? "僅供觀察，尚無可進入交易研究的確認事件。" : "已可進入獨立價格研究；尚未代表正式提名或可成交。"}</p>
    <dl className={styles.metrics}>{Object.entries(value.conditions).map(([key, status]) => <div key={key}><dt>{labels[key] ?? key}</dt>
      <dd>{status === "pass" ? "成立" : status === "fail" ? "未成立" : "未知"}</dd></div>)}</dl>
    <details><summary>可檢算的品質證據</summary><dl className={styles.metrics}>{Object.entries(value.measurements).map(([key, v]) =>
      <div key={key}><dt>{measurementLabel(key)}</dt><dd>{number(v)}</dd></div>)}</dl>
      <p className={styles.muted}>後半／前半比值愈低代表收縮較強；不合成分數，也不據此強制排除普通箱型。</p>
      <p>{value.quality_reasons.join("、")}</p></details>
    <details><summary>完成日事件回放</summary><div className={styles.tableScroll}><table><thead><tr>
      <th>日期</th><th>階段</th><th>收盤</th><th>前日 ATR</th><th>RVOL</th><th>CLV</th><th>理由</th>
    </tr></thead><tbody>{value.transitions.map(t => <tr key={t.date}><td>{t.date}</td><td>{consolidationPhases[t.phase]}</td>
      <td>{number(t.close)}</td><td>{number(t.reference_atr)}</td><td>{number(t.rvol)}</td><td>{number(t.close_fraction)}</td><td>{t.reason_codes.join("、")}</td></tr>)}</tbody></table></div></details>
  </section>;
}
