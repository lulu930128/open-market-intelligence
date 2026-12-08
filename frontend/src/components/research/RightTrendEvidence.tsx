import type { RightTrendEvidence as Evidence } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";

const number = (value: number | null | undefined) => value == null ? "未知" : value.toLocaleString("zh-TW", { maximumFractionDigits: 4 });
export const rightPhases: Record<string, string> = {
  WATCHING: "方向已成立，等待觸發", NEAR_TRIGGER: "接近區間邊界", CLOSE_CONFIRMED: "帶量收盤確認",
  PRICE_BREAKOUT_VOLUME_UNCONFIRMED: "價格越界，量能未確認", VOLUME_UNKNOWN: "價格越界，量能未知",
  CLOSE_LOCATION_UNCONFIRMED: "價格越界，收盤位置未確認", INVALIDATED: "結構失效", DATA_UNKNOWN: "區間不可靠",
};
const conditions: Record<string, string> = { ma_alignment: "均線方向", swing_high_sequence: "高點順勢（HH／LH）",
  swing_low_sequence: "低點順勢（HL／LL）", dmi_direction: "DI 方向", adx_strength: "ADX 強度（參考25）",
  long_background: "MA60 背景", price_confirmation: "收盤越過完整窗口邊界", local_resumption: "收盤越過局部觸發價",
  volume_confirmation: "RVOL20 確認", close_location: "CLV 確認" };
const labels: Record<string, string> = { directional_trend: "方向趨勢", confirmed_impulse: "已確認推進段", pullback: "逆向回檔",
  flag_like: "類旗形", compression: "波幅收斂", tight_range: "窄幅區間", rectangle_envelope: "水平包絡區間", resumption: "再次延續" };
const measures: Record<string, string> = { atr_prior: "前日 ATR", atr_current: "當日 ATR", ma20_slope_prior_atr: "MA20 斜率／前日 ATR",
  ma20_distance_prior_atr: "收盤距 MA20／前日 ATR", ma60_distance_prior_atr: "收盤距 MA60／前日 ATR",
  adx14: "ADX14", plus_di14: "+DI14", minus_di14: "−DI14", rvol20: "RVOL20（不含今日）", volume_baseline20: "前20日均量",
  clv: "CLV 收盤位置", window_breakout_trigger: "正式確認價（前窗口邊界＋ATR 緩衝）",
  range_width_prior_atr: "區間寬／前日 ATR", distance_trigger_prior_atr: "距觸發／前日 ATR",
  range_contraction: "後半／前半波幅", pullback_to_impulse_volume: "整理／推進段均量", pullback_to_prior20_volume: "整理／前20日均量" };
const status = { pass: "通過", fail: "基準日未達", unknown: "未知" };

export default function RightTrendEvidence({ value }: { value: Evidence }) {
  const fib = value.fibonacci;
  const measurements = Object.entries(value.measurements).filter(([key]) => key in measures);
  const fibSummary = fib.status !== "available" ? "已確認錨點不足" : fib.alignment_status === "aligned" ? "部分投影已對齊" : "對齊尚未確認";
  return <section aria-label="右側盤後預備研究">
    <div className={styles.evidenceHeading}><h4>右側結構與確認條件</h4>
      <span className={styles.badge} data-tone={value.phase === "INVALIDATED" || value.phase === "DATA_UNKNOWN" ? "warning" : undefined}>
        {rightPhases[value.phase] ?? value.phase}</span>
    </div>
    <p>以下條件依研究基準日記錄。基準日未達或參考指標不符，不能單獨判定結構失效。</p>
    <dl className={styles.metrics}>
      <div><dt>距區間邊界（0 只代表到達邊界）</dt><dd>{value.proximity_status === "valid" ? number(value.proximity_fraction) : "不參與近觸發排序"}</dd></div>
      <div><dt>整理／修正區間</dt><dd>{number(value.lower)}～{number(value.upper)}</dd></div>
      <div><dt>局部延續參考價</dt><dd>{number(value.trigger)}</dd></div>
      <div><dt>區間資料日期</dt><dd>{value.range_start}～{value.range_end}</dd></div>
    </dl>
    <p>結構：{value.structure_labels.map(key => labels[key] ?? key).join("、")}。類旗形目前採水平包絡，未估算斜向動態邊界。</p>
    <dl className={styles.metrics}>{Object.entries(value.conditions).map(([key, state]) => <div key={key}><dt>{conditions[key] ?? key}</dt>
      <dd><span className={styles.conditionState} data-state={state}>{status[state]}</span></dd></div>)}</dl>
    {!!value.invalidation_reasons.length && <p className={styles.caveat}>前次結構：{value.invalidation_reasons.join("、")}</p>}
    {!!measurements.length && <details><summary>進階技術數值（{measurements.length}）</summary>
      <dl className={styles.metrics}>{measurements.map(([key, amount]) => <div key={key}><dt>{measures[key]}</dt><dd>{number(amount)}</dd></div>)}</dl>
    </details>}
    <details><summary>Fibonacci 投影與真實結構 · {fibSummary}</summary>
    <p>投影是價格尺規，不能當成已存在支撐／壓力，也不能單獨產生正式停損。Price Map 對齊：{fib.alignment_status === "aligned" ? "部分投影落在真實結構內" : "尚未確認"}。</p>
    {fib.status === "available" ? <>
      <p>低點 {number(fib.low?.price)}（{fib.low?.pivot_date}，{fib.low?.confirmed_date} 確認）；高點 {number(fib.high?.price)}（{fib.high?.pivot_date}，{fib.high?.confirmed_date} 確認）。</p>
      <dl className={styles.metrics}>{([['retracement', fib.retracements], ['extension', fib.extensions]] as const).flatMap(([kind, values]) => Object.entries(values).map(([ratio, price]) =>
        <div key={`${kind}:${ratio}`}><dt>{kind === "retracement" ? "回撤" : "延伸"} {ratio}</dt><dd>{number(price)} · {fib.aligned_zone_ids[`${kind}:${ratio}`]?.join("、") || "未對齊"}</dd></div>))}</dl>
    </> : <p>已確認推進段錨點不足；未使用 provisional pivot 補值。</p>}
    </details>
    <details><summary>價格基準、錨點與研究限制</summary><p>價格基準：{value.price_basis}</p>
      <pre>{JSON.stringify({ basis_revision: value.basis_revision, technical_revision: value.technical_revision,
        anchors: value.anchors, limitations: value.limitations, projection_reasons: fib.reason_codes }, null, 2)}</pre></details>
  </section>;
}
