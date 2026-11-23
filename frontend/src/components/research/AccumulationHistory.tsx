import type { EventHistory } from "@/types/researchTrade";
import styles from "./ResearchCandidates.module.css";

const pct = (value: number | null, ratio = false) => value === null ? "未知" : `${(value * (ratio ? 100 : 1)).toFixed(2)}%`;
const yes = (value: boolean | null) => value === null ? "不適用／未知" : value ? "是" : "否";
const statuses = { available: "可供描述性比較", insufficient_samples: "樣本不足，無法推定概率", data_blocked: "歷史資料資格不足", not_triggered: "尚未拉升，等待事件觸發後比較" };

export default function AccumulationHistory({ history }: { history?: EventHistory | null }) {
  if (!history) return <p className={styles.caveat}>此筆尚未保存歷史相似事件研究；不能推定歷史風險。</p>;
  return <section aria-label="同股歷史相似事件"><h3>同股歷史相似事件</h3>
    <p>{statuses[history.status]}。歷史比較不影響候選保留。</p>
    {history.warnings.some(w => w.startsWith("HISTORICAL_GIVEBACK_RISK")) && <p className={styles.caveat}><strong>歷史回吐風險</strong>：相似事件常見回吐，仍保留本次候選，請留意突破位與起漲區。</p>}
    <p>資料 {history.from_date ?? "未知"} ～ {history.as_of}，{history.input_bar_count} 根{history.requested_bar_count ? `／要求 ${history.requested_bar_count} 根` : ""}；相似事件 {history.matching_count} 筆。
      排除重疊／重複觸發 {history.excluded_overlap_count}，輸入未合格截面 {history.excluded_input_count}。</p>
    {history.horizons.map(h => <section key={h.sessions} aria-label={`${h.sessions} 日歷史統計`}>
      <h4>後續 {h.sessions} 個完成交易日</h4>
      <p>有效 {h.sample_count}；未成熟 {h.immature_count}；缺資料 {h.missing_count}。{!h.sufficient && "樣本不足，無法推定概率。"}</p>
      <dl className={styles.metrics}>
        <div><dt>平均／中位收盤報酬</dt><dd>{pct(h.mean_return_pct)}／{pct(h.median_return_pct)}</dd></div>
        <div><dt>平均 MFE／MAE</dt><dd>{pct(h.mean_mfe_pct)}／{pct(h.mean_mae_pct)}</dd></div>
        <div><dt>跌回突破位（分母 {h.breakout_sample_count}）</dt><dd>{pct(h.below_breakout_rate, true)}</dd></div>
        <div><dt>跌回起漲區（分母 {h.sample_count}）</dt><dd>{pct(h.below_launch_rate, true)}</dd></div>
        <div><dt>回吐比例（分母 {h.sample_count}）</dt><dd>{pct(h.giveback_rate, true)}</dd></div>
      </dl>
    </section>)}
    <details><summary>代表日期與逐事件檢算（{history.events.length} 筆）</summary>
      <p className={styles.muted}>依日期保留最早事件；20 日結果窗口不重疊，近期未成熟者另計。相似度按各特徵標準化距離等權平均，不用後續報酬選樣本。</p>
      {history.events.map(event => <details key={event.event_date}><summary>{event.event_date} · 相似度 {(event.similarity * 100).toFixed(1)}%</summary>
        {event.outcomes.map(o => <div key={o.sessions}><p>{o.sessions} 日：{o.status === "complete"
          ? `截至 ${o.end_date}；收盤 ${pct(o.close_return_pct)}，MFE ${pct(o.mfe_pct)}，MAE ${pct(o.mae_pct)}；跌回突破位 ${yes(o.below_breakout)}，起漲區 ${yes(o.below_launch)}，回吐 ${yes(o.giveback)}`
          : o.status === "immature" ? "未成熟，不列入分母" : "缺資料，不列入分母"}</p>
          {o.reference_close != null && <p className={styles.muted}>事件收盤 {o.reference_close}；期末收盤 {o.end_close ?? "未知"}；期間最高 {o.maximum_high ?? "未知"}／最低 {o.minimum_low ?? "未知"}（同一還原基準）。</p>}</div>)}
        <pre>{JSON.stringify({ features: event.features, normalized_distances: event.feature_distances }, null, 2)}</pre>
      </details>)}
    </details>
    {history.limitations.map(message => <p className={styles.caveat} key={message}>{message}</p>)}
    <details><summary>歷史資料版本與限制原因</summary><pre>{JSON.stringify({ price_basis: history.price_basis,
      basis_revision: history.basis_revision, technical_revision: history.technical_revision, warnings: history.warnings }, null, 2)}</pre></details>
  </section>;
}
