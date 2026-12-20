"use client";

import { useEffect, useMemo, useState } from "react";
import { FuturesStudy } from "./FuturesStudy";
import { fetchJson } from "@/lib/api";
import type { HorizonComparison } from "@/types/market";
import { PriceMapHorizons } from "../stock-detail/PriceMapHorizons";
import { formatPrice } from "../stock-detail/stockDetailFormatters";
import styles from "./ResearchCandidates.module.css";

const path = "/api/research/trade-proposals/swing-board";
type Market = "TW" | "US";
type Board = {
  market: Market; basis: string; quality: string; reviewed: number; universe: number;
  previous_basis: string | null; previous_quality: string | null; legacy_prices: number;
  dropped_count: number; dropped: {symbol: string; direction: string}[];
  regime: {sample: number; label: string; breadth: number | null; sectors: {
    name: string; rs20: number; sample: number; positive_flow_pct: number | null; flow_sample: number
  }[]};
  range_evaluated: number; candidates: number;
  items: { symbol: string; name?: string; direction: string; stage: string; families: string[];
    legacy_rank: number; rank: number; change: number | null; event: string; sector: string | null; leader: boolean | null;
    flow: number | null; rs20: number | null; acceleration: number | null; strategy_changes: Record<string,string>;
    factors: Record<string, number>; score: number }[];
};
type Detail = { market: Market | "TWSE" | "TPEX"; stock_id: string; horizon_comparison?: HorizonComparison;
  missing: string[]; warnings: string[]; limitations: string[] };
const labels: Record<string, string> = {
  ANALOG_SAMPLE_SMALL: "相似樣本不足", ANALOG_HOLD_WEAK: "相似行情守穩偏少",
  relative: "相對強弱", acceleration: "強弱變化", industry: "產業", leadership: "方向領先",
  probe: "試探確認", standard: "標準回測", deep: "深度回測", above: "突破上緣", below: "跌破下緣",
  inside: "區間內", MISSING_STRUCTURE: "缺少進場或防守結構", INVALID_STRUCTURE_ORDER: "結構順序不適用",
  ENTRY_BEYOND_WEEKLY_ZONE: "進場超出週線結構", INSUFFICIENT_WINDOWS: "樣本不足",
  RARE_TOUCH: "歷史少見觸價", OPEN_TREND_NO_FIXED_TARGET: "暫無固定目標",
  DUPLICATE_ENTRY: "與標準回測同價", EXTENDED_WAIT: "回測距離較遠",
  maturity: "成熟度", confirmation: "多策略確認", plan_input: "方案證據", direction: "方向",
  conflict: "反向訊號", range: "區間", reversal: "反轉", trend: "趨勢", volume: "量價", technical: "技術分數",
};
const label = (key: string) => labels[key] ?? key;

function Study({ market, symbol, direction, wait, basis }: {
  market: Market; symbol: string; direction: string; wait: number; basis?: string;
}) {
  const [detail, setDetail] = useState<Detail | null>();
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => fetchJson<Detail>(path + "/" + encodeURIComponent(symbol), { market, wait },
      {signal: controller.signal, timeoutMs: 65000}).then(d => {
        const sameMarket = d.market === market || (market === "TW" && ["TWSE", "TPEX"].includes(d.market));
        if (!controller.signal.aborted) setDetail(d.stock_id === symbol && sameMarket ? d : null);
      }).catch(() => { if (!controller.signal.aborted) setDetail(null); }), 150);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [market, symbol, wait]);
  if (!detail) return <p role="status">{detail === null ? "研究資料讀取失敗" : "正在核對收盤與結構…"}</p>;
  const map = detail.horizon_comparison;
  if (!map) return <p>結構不足 · {detail.missing?.join("、")}</p>;
  const data = map.opportunity;
  return <div data-testid="swing-study" className="text-xs leading-6">
    <h3>{symbol} · {direction === "long" ? "多方" : "空方"}研究 · {market === "US" ? "美元" : "新台幣"}</h3>
    {basis && basis !== map.reference_date && <p role="alert">排名與結構日期不同，請重新核對。</p>}
    <PriceMapHorizons comparison={map} />
    {data ? <>
      <p>完成日線 {data.sessions} 筆 · 已評估 {data.evaluated_windows.join(" / ") || "無"} 日區間</p>
      {data.ranges.map(r => <div key={r.sessions}>{r.sessions} 日　{formatPrice(r.lower)}–{formatPrice(r.upper)}
       　{r.alternating_tests} 次交替測試 · {label(r.state)}</div>)}
      {!data.ranges.length && <p>未確認整理區間</p>}
      <div className="overflow-x-auto"><table className="w-full text-left tabular-nums">
        <thead><tr>{["方案", "參考進場", "等待", "歷史觸價", "失效參考", "分段目標 / 毛 R", "TP1 後保護"].map(s =>
          <th key={s} className="whitespace-nowrap pr-3">{s}</th>)}</tr></thead>
        <tbody>{data.scenarios.filter(s => s.direction === direction).map(s =>
          <tr key={s.mode} className="border-t border-omi-border-subtle align-top">
            <td className="py-2 pr-3">{label(s.mode)}<div>{s.reasons.map(label).join("、")}</div></td>
            <td>{formatPrice(s.entry)}<div>{s.distance_atr != null && `距 ${s.distance_atr} ATR`}</div></td>
            <td>{s.wait_sessions} 日</td>
            <td>{s.history ? `${s.history.touched}/${s.history.windows} ${s.history.touch_pct == null ? "" : s.history.touch_pct+"%"}` : "—"}</td>
            <td>{formatPrice(s.invalidation)}</td>
            <td>{s.targets.map((t, i) => <div key={i} title={t.source}>TP{i+1}　{formatPrice(t.price)} / {t.gross_rr}R</div>)}</td>
            <td>{formatPrice(s.after_tp1_stop)}</td>
          </tr>)}</tbody>
      </table></div>
      <p>按互不重疊的歷史窗口統計同幅度回測。未滿 20 組只列次數。觸價不保證成交，毛 R 未計交易成本。試探採收盤參考，空方須另核券源。</p>
      <p>保護價須在交易計畫另行確認，僅第一段全數成交後適用。所有價格均為研究參考。</p>
    </> : <p>缺少同基準的日線歷史，暫無方案。</p>}
    <details><summary>資料限制</summary>{[...detail.warnings ?? [], ...detail.limitations ?? [], ...map.limitations].join(" · ")}</details>
  </div>;
}

export default function SwingBoard({ market }: { market: Market }) {
  const [reload, setReload] = useState(0);
  const [offset, setOffset] = useState(0);
  const [stage, setStage] = useState("all");
  const [input, setInput] = useState("");
  const [symbol, setSymbol] = useState("");
  const [direction, setDirection] = useState("long");
  const [wait, setWait] = useState(5);
  const request = useMemo(() => ({
    revision: reload, params: { market, stage, offset, limit: 30 },
  }), [market, stage, offset, reload]);
  const [result, setResult] = useState<{request: typeof request; board: Board | null}>();
  const board = result?.request === request ? result.board : undefined;
  useEffect(() => {
    if (!request.revision) return;
    const controller = new AbortController();
    fetchJson<Board>(path, request.params, {signal: controller.signal, timeoutMs: 30000})
      .then(b => {
        if (!controller.signal.aborted) setResult({request, board: b.market === request.params.market ? b : null});
      })
      .catch(() => { if (!controller.signal.aborted) setResult({request, board: null}); });
    return () => controller.abort();
  }, [request]);
  return <details className={styles.panel} data-testid="swing-board"
    onToggle={e => { if (e.currentTarget.open && !reload) setReload(1); }}>
    <summary className="cursor-pointer font-semibold">波段研究 · 提前觀察與優先排名</summary>
    <p>兩類各自計分，合榜每三席保留一席給提前觀察。分數只供同市場研究排序，不代表勝率。</p>
    <label>每頁 30 筆　<select value={stage} onChange={e=>{setOffset(0);setStage(e.target.value);}}>
      <option value="all">全部方向</option><option value="early">提前觀察</option><option value="review">重點研究</option>
    </select></label>
    {board && board.market === market ? <>
      <p>{board.basis} · {board.quality === "complete" ? "完整" : "資料受限"} · 有效評估 {board.reviewed}/{board.universe}
        　候選方向 {board.candidates}　中大型區間評估 {board.range_evaluated} 檔</p>
      <p>{board.regime.label} · 20 日上漲占比 {board.regime.breadth == null ? "—" : board.regime.breadth+"%"}（{board.regime.sample} 檔）
        {board.previous_basis && <> · 對照 {board.previous_basis}{board.previous_quality !== "complete" && "（資料受限）"}</>}</p>
      <details>
        <summary className="cursor-pointer">產業相對強弱與參與度 · {board.regime.sectors.length} 組</summary>
        <p>相對強弱為近 20 日漲跌幅減樣本中位數，變化與五個交易日前比較，單位為百分點。產業按現有分類，至少三檔才列中位數。</p>
        <p>{market === "TW" ? "參與度為法人淨買超檔數占比。" : "參與度為有量比資料且收漲的比例，量比以昨日成交量為基準，正負依漲跌，不能推斷法人流向。"}至少三筆有效觀察才列比例。</p>
        <div className="max-h-48 overflow-auto"><table className="w-full text-left text-xs leading-6">
          <thead><tr><th>產業</th><th>樣本</th><th>相對強弱</th><th>參與度</th></tr></thead>
          <tbody>{board.regime.sectors.map(s=><tr key={s.name}><td>{s.name}</td><td>{s.sample}</td><td>{s.rs20}</td>
            <td>{s.positive_flow_pct == null ? "—" : s.positive_flow_pct+"%"}（{s.flow_sample} 檔）</td></tr>)}</tbody>
        </table></div>
      </details>
      {board.legacy_prices > 0 && <p>舊掃描有 {board.legacy_prices} 檔採未還原價格比對，除權息或分割可能扭曲強弱。</p>}
      <div className="max-h-80 overflow-auto"><table className="w-full text-left text-xs leading-7">
        <thead><tr><th>排名 / 個股</th><th>研究方向</th><th>產業 / 相對強弱 / 變化</th><th>{market === "TW" ? "法人淨買賣（股）" : "漲跌量比"}</th><th>分數</th><th>評分與策略變化</th></tr></thead>
        <tbody>{board.items.map(r => <tr key={r.symbol+r.direction}>
          <td><button type="button" onClick={() => {setInput(r.symbol);setSymbol(r.symbol);setDirection(r.direction);}}>
            {r.rank}　{r.symbol} {r.name}</button><div>{r.event} {r.change ? Math.abs(r.change)+" 名" : ""}</div></td>
          <td>{r.direction === "long" ? "多" : "空"} · {r.stage === "early" ? "提前觀察" : "重點研究"} · {r.families.map(label).join("、")}</td>
          <td>{r.sector ?? "未分類"} {r.leader && "· 方向領先"}<div>{r.rs20?.toFixed(2) ?? "—"} / {r.acceleration?.toFixed(2) ?? "—"}</div></td>
          <td>{r.flow?.toLocaleString() ?? "—"}</td>
          <td>{r.score}</td><td><details><summary className="cursor-pointer">查看依據</summary>舊榜第 {r.legacy_rank} 名 ·
            {Object.entries(r.factors).map(([k,v])=>label(k)+" "+v).join(" · ")}
            <p>{Object.entries(r.strategy_changes).map(([k,v])=>label(k)+" "+v).join(" · ")}</p>
          </details></td>
        </tr>)}</tbody>
      </table></div>
      {board.dropped_count > 0 && <details><summary>前期未續列 {board.dropped_count} 筆，可能含資料缺口</summary>
        本頁　{board.dropped.map(r=>r.symbol+(r.direction==="long"?" 多":" 空")).join("、") || "—"}</details>}
      <div className="flex gap-4"><button type="button" disabled={!offset} onClick={()=>setOffset(offset-30)}>上一頁</button>
        第 {offset/30+1} 頁<button type="button" disabled={offset+30 >= Math.max(board.candidates,board.dropped_count)} onClick={()=>setOffset(offset+30)}>下一頁</button></div>
      </> : <p>{board === null ? "排名讀取失敗" : "讀取掃描結果…"}</p>}
    <form className="my-3 flex flex-wrap gap-3" onSubmit={e=>{e.preventDefault();setSymbol(input.trim().toUpperCase());}}>
      <button type="button" onClick={()=>setReload(r=>r+1)}>重讀排名</button>
      <input aria-label="波段研究代號" required placeholder="輸入個股代號" value={input} onChange={e=>setInput(e.target.value)}/>
      <select aria-label="波段方向" value={direction} onChange={e=>setDirection(e.target.value)}>
        <option value="long">多方</option><option value="short">空方</option></select>
      <label>標準等待 <select value={wait} onChange={e=>setWait(Number(e.target.value))}>
        {[3,5,10,20].map(n=><option key={n} value={n}>{n} 個交易日</option>)}</select></label>
      <button>比較進場方案</button>
    </form>
    {market === "TW" && direction === "short" && /^\d{4,6}$/.test(symbol) && <FuturesStudy key={symbol} symbol={symbol}/>}
    {symbol && <Study key={symbol+":"+wait+":"+reload} {...{market,symbol,direction,wait}} basis={board?.basis}/>}
  </details>;
}
