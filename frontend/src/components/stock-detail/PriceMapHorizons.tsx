import type { HorizonComparison, HorizonZone } from "@/types/market";
import { formatPrice } from "./stockDetailFormatters";

const frames = { daily: "日線", weekly: "週線", monthly: "月線" };
const labels = { short: "短線", swing: "中期波段", long: "中長期" };
const messages: Record<string, string> = {
  BASIS_MISMATCH: "收盤基準或參數版本不一致",
  STRUCTURE_NOT_CURRENT_OR_USABLE: "此週期缺少可用的最新結構",
  NO_STRUCTURAL_SUPPORT: "下方沒有合格支撐",
  NO_STRUCTURAL_RESISTANCE: "上方沒有合格壓力",
  "The current weekly/monthly bar is incomplete; decision fields use the latest completed period while current_partial_indicator is observational only.":
    "當期尚未結束，結構採用上一個已完成週期。",
};

function Zones({ zone, blocked, levels, side }: {
  zone: HorizonZone | null; blocked: boolean; levels?: HorizonZone[]; side: string;
}) {
  if (!zone) return <span className="text-omi-text-subtle">{blocked ? "無法比較" : "無合格結構"}</span>;
  return (levels?.length ? levels : [zone]).map((item, index) => (
    <div key={item.zone_id} className="mb-1">
      <div className="font-semibold tabular-nums">
        {side}{index+1}　{formatPrice(item.lower_bound)}–{formatPrice(item.upper_bound)}
        {item.zone_id === zone.zone_id && " 主"}
      </div>
      <div className="text-[11px] text-omi-text-muted">
        距 {item.distance_pct.toFixed(2)}%
        {item.overlaps.length > 0 && ` · 與${item.overlaps.map(f => frames[f]).join("、")}重疊`}
      </div>
    </div>
  ));
}

const modes: Record<string, string> = { standard: "標準", deep: "深度" };
const actions: Record<string, string> = {
  probe: "試單", add: "回測加碼", reduce: "TP1 減半", protect: "調整保護", exit: "觸及防守",
};

export function PriceMapHorizons({ comparison }: { comparison: HorizonComparison }) {
  const vegas = comparison.vegas_context;
  return (
    <section data-testid="tw-price-map-horizons" aria-label="三尺度結構比較"
      className="border-b border-omi-border-subtle px-4 py-3 text-xs leading-5 text-omi-text-strong">
      <div className="flex flex-wrap justify-between gap-x-3">
        <h3 className="font-semibold">三尺度結構比較</h3>
        <span className="text-omi-text-muted">{comparison.reference_date} 收盤 {formatPrice(comparison.reference_price)}</span>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[340px] text-left">
          <thead className="text-omi-text-muted"><tr><th>研究週期</th><th>支撐區</th><th>壓力區</th></tr></thead>
          <tbody>
            {comparison.rows.map(row => (
              <tr key={row.horizon} data-horizon={row.horizon}
                className={row.horizon === comparison.default_horizon ? "bg-omi-accent/10" : "border-t border-omi-border-subtle"}>
                <th scope="row" className="py-2 pr-2 align-top font-medium">
                  {labels[row.horizon]} · {frames[row.timeframe]}
                  <div className="text-[11px] text-omi-text-muted">{row.window}</div>
                  {(row.warnings.length > 0 || row.status !== "ready") && (
                    <details className="max-w-40 break-words text-[11px] font-normal text-omi-warning">
                      <summary className="cursor-pointer">{row.status === "blocked" ? "基準或資料受限" : row.status === "partial" ? "部分結構" : "資料提醒"}</summary>
                      {[...row.reasons, ...row.warnings].map(code => messages[code] ?? code).join(" · ")}
                    </details>
                  )}
                </th>
                <td className="align-top py-2 pr-2"><Zones side="S" levels={row.supports} zone={row.support} blocked={row.status === "blocked"} /></td>
                <td className="align-top py-2"><Zones side="R" levels={row.resistances} zone={row.resistance} blocked={row.status === "blocked"} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-1 text-omi-text-muted">日線 Vegas 輔助參考　{vegas
        ? `EMA144 / 169　${formatPrice(vegas.ema144)} / ${formatPrice(vegas.ema169)}`
        : "資料不足"}</p>
      <p className="text-[11px] text-omi-text-subtle">各層按距收盤由近至遠排列。主結構優先比較跨週期重疊與強度。標準回測取日線最近區，深度回測取週線主區。</p>
      {comparison.opportunity && <>
        <details className="mt-2">
          <summary className="cursor-pointer font-medium">相似行情下的觸價與守穩</summary>
          <p>同向 20 日趨勢、相近 ATR 比例，按各方案等待天數切分。觸價後整段未碰防守且期末收回進場價才算守穩。未滿 20 組不列比例，觸價不代表成交。</p>
          {comparison.opportunity.scenarios.map(s => s.mode !== "probe" && (
            <p key={s.direction+s.mode} className="tabular-nums">
              {s.direction === "long" ? "多" : "空"}方 · {modes[s.mode]} {s.wait_sessions} 日　
              {s.similar ? <>{s.similar.windows} 組　觸價 {s.similar.touched}　守穩 {s.similar.held}
                {s.similar.held_per_window_pct != null && <>（占全部 {s.similar.held_per_window_pct}%）</>}</> : "無可比較方案"}
            </p>
          ))}
        </details>
        <details className="mt-1">
          <summary className="cursor-pointer font-medium">歷史試單、加減碼與動態保護</summary>
          <p>近 120 日各方向第一次突破 60 日整理區。收盤試一單位，回測守住突破邊界加一單位，防守設在區間另一端。收盤達初始風險一倍減半，其後採新五日轉折外推 0.25 ATR，僅鎖利收緊，次日起生效。僅模擬訊號，未計成交成本，不會修改委託。</p>
          {comparison.opportunity.lifecycle?.length ? comparison.opportunity.lifecycle.map(example => (
            <div key={example.direction} className="mt-1 tabular-nums">
              <strong>{example.direction === "long" ? "多" : "空"}方　回測 {formatPrice(example.retest)}　TP1 {formatPrice(example.tp1)}</strong>
              {example.events.map(event => <p key={event.day}>{event.day}　{actions[event.action]} {formatPrice(event.reference)}　剩 {event.units} 單位　防守 {formatPrice(event.stop)}</p>)}
            </div>
          )) : <p>可用歷史內沒有符合條件的案例。</p>}
        </details>
      </>}
    </section>
  );
}
