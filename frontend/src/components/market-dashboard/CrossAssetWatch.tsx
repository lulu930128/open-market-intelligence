"use client";

import {useEffect, useRef, useState} from "react";
import {fetchJson, requestJson} from "@/lib/api";
import styles from "./CrossAssetWatch.module.css";

const path = "/api/resource-market/observation";
const groups = {focus:"重點", metals:"金屬", energy:"能源", fx:"外匯", crypto:"加密貨幣", all:"全部"};
type Group = keyof typeof groups;
type Item = {
  symbol:string; name:string; resource_key:string | null; group:Exclude<Group,"focus"|"all">;
  instrument:string | null; provider:string | null; unit:string | null;
  status:"current"|"stale"|"missing"|"partial"; expected:string | null; as_of:string | null;
  close:number | null; change_1:number | null; change_5:number | null; change_20:number | null;
  low_20:number | null; high_20:number | null; closes:number[]; invalid_ohlc:number;
  trend:"up"|"down"|"mixed"|null; unusual:boolean|null;
};
type Board = {generated_at:string; items:Item[]};
const focus = ["GC","SI","CL","BTC","ETH","USD-TWD","USD-JPY","EUR-USD"];
const status = {current:"當期",stale:"過期",missing:"缺資料",partial:"不完整"};
const context = {
  metals:"黃金、白銀可對照避險情緒，銅可搭配工業股觀察。近月期貨換月會影響走勢。",
  energy:"對照航空、運輸及石化成本。近月期貨換月會影響走勢。",
  crypto:"對照風險偏好。採現貨 UTC 日線，USDT 以台幣報價，其他幣以 USDT 報價。",
  fx:"上漲表示左側貨幣相對右側走強。正反向匯率分別取價，請勿重複計入市場訊號。",
};
const fmt = (n:number|null)=>n==null ? "—" : n.toLocaleString("zh-TW",{maximumSignificantDigits:7});
function Change({value}:{value:number|null}) {
  if(value==null) return <>—</>;
  return <span className={value>0?styles.up:value<0?styles.down:undefined}>
    {value.toLocaleString("zh-TW",{signDisplay:"exceptZero",minimumFractionDigits:2,maximumFractionDigits:3})}%
  </span>;
}
function Line({values}:{values:number[]}) {
  if(values.length<2) return <>—</>;
  const lo=Math.min(...values), hi=Math.max(...values);
  const coords=values.map((v,i)=>[2+i*100/(values.length-1),hi===lo?15:27-24*(v-lo)/(hi-lo)]);
  return <svg width="104" height="30" viewBox="0 0 104 30" aria-hidden="true">
    <path d="M2 28H102" stroke="currentColor" opacity=".16"/>
    <polyline fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinejoin="round"
      points={coords.map(c=>c.join(",")).join(" ")}/>
    <circle cx="102" cy={coords[coords.length-1][1]} r="2" fill="currentColor"/>
  </svg>;
}

export default function CrossAssetWatch({expanded=false,onSelect}:{
  expanded?:boolean;onSelect?:(symbol:string,resourceKey:string|null)=>void;
}){
  const [open,setOpen]=useState(expanded);
  const [group,choose]=useState<Group>("focus");
  const [revision,reload]=useState(0);
  const [result, setResult] = useState<{revision: number; board?: Board; failed: boolean}>();
  const board = result?.board;
  const loading = open && result?.revision !== revision;
  const error = result?.revision === revision && result.failed;
  const [progress,report]=useState("");
  const [busy,lock]=useState(false);
  const running=useRef<AbortController|null>(null);
  const container=useRef<HTMLDetailsElement>(null);
  useEffect(()=>()=>running.current?.abort(),[]);
  useEffect(()=>{
    if(!open) return;
    const controller=new AbortController();
    fetchJson<Board>(path,{}, {signal:controller.signal,timeoutMs:25000}).then(b=>{
      if (!controller.signal.aborted) setResult({revision, board: b, failed: false});
    }).catch(() => {
      if (!controller.signal.aborted) {
        setResult(previous => ({revision, board: previous?.board, failed: true}));
      }
    });
    return ()=>controller.abort();
  },[open,revision]);
  const items=board?.items ?? [];
  const shown=group==="focus" ? focus.flatMap(key=>items.filter(r=>r.symbol===key))
    : items.filter(r=>group==="all" || group===r.group);
  const limited=shown.filter(r=>r.status!=="current"||r.invalid_ohlc>0);
  async function update(rows:Item[]){
    if(running.current) return;
    const controller=new AbortController();
    running.current=controller;
    lock(true);
    const issues:string[]=[];
    let done=0;
    for(const item of rows){
      if(controller.signal.aborted) break;
      report("更新日線 "+item.symbol+" · "+(done+1)+" / "+rows.length);
      const crypto=item.group==="crypto";
      try{
        const res=await requestJson<{status:string;error_count:number;skipped_count:number}>(
          crypto?"/api/crypto-market/ohlcv/refresh":"/api/resource-market/ohlcv/refresh",
          {method:"POST",signal:controller.signal},
          {symbols:item.symbol,interval:"1d",limit:22,...(crypto?{research:true}:{})},{timeoutMs:25000});
        if(res.status!=="success" || res.error_count || res.skipped_count) issues.push(item.symbol);
      }catch{issues.push(item.symbol);}
      done++;
    }
    running.current=null;
    report((controller.signal.aborted?"已停止後續更新":"已請求 "+done+" 項")+"，以重讀資料日為準。"+
      (issues.length?" 需核對 "+issues.join("、"):""));
    lock(false);reload(n=>n+1);
  }
  function select(r:Item){
    onSelect?.(r.symbol,r.resource_key);
    setOpen(false);
    container.current?.scrollIntoView({block:"start"});
  }
  return <details className={styles.panel} data-testid="cross-asset-watch" ref={container}
      open={open} onToggle={e => {
        const nextOpen = e.currentTarget.open;
        if (nextOpen && !open) reload(n => n + 1);
        setOpen(nextOpen);
      }}>
    <summary>跨市場觀察 <span>金屬 · 能源 · FX · 加密貨幣</span></summary>
    <div className={styles.tools}>
      <div className={styles.tabs}>{(Object.keys(groups) as Group[]).map(key=>
        <button type="button" key={key} aria-pressed={group===key} onClick={()=>choose(key)}>{groups[key]}</button>)}</div>
      <div className={styles.tabs}>
        <button type="button" disabled={loading||busy} onClick={()=>{report("");reload(n=>n+1);}}>重讀快取</button>
        {busy?<button type="button" onClick={()=>running.current?.abort()}>停止後續更新</button>:
          <button type="button" disabled={loading||!shown.length||error} onClick={()=>update(shown)}>更新本組日線（{shown.length}）</button>}
      </div>
    </div>
    {progress && <div role="status">{progress}</div>}
    {loading && <div role="status">讀取已完成日線…</div>}
    {error && <div role="alert">無法重讀，請重試。{board && "以下為前次快照。"}</div>}
    {board && <>
      <div className={styles.note}>{group==="all"||group==="focus"?"商品採近月期貨，外匯採現貨，加密貨幣採 UTC 現貨日線。":context[group]}
        {" "}收盤資料，非即時報價。{onSelect && " 點選標的可開啟原有圖表。"}</div>
      {limited.length>0 && <div className={styles.note}>資料提醒　{limited.map(r=>
        r.symbol+" "+(r.status!=="current"?status[r.status]:"僅採收盤")).join(" · ")}</div>}
      <div className={styles.scroll} tabIndex={0} aria-label="各市場日線比較">
        <table><thead><tr>{["標的","收盤","1 期","5 期","20 期","收盤走勢","方向","20 期收盤區間","資料日"].map(k=><th key={k}>{k}</th>)}</tr></thead>
        <tbody>{shown.map(r=>{
          const title=r.group==="fx" ? r.symbol.replace("-","/") : r.name;
          return <tr key={r.symbol}>
            <th scope="row">{onSelect ? <button type="button" onClick={()=>select(r)}>{title}</button> : title}
              <small>{r.group==="crypto"?r.instrument:r.group==="fx"?r.provider:r.symbol+" · 近月"}</small></th>
            <td>{fmt(r.close)}<small>{r.unit}</small></td>
            <td><Change value={r.change_1}/></td><td><Change value={r.change_5}/></td><td><Change value={r.change_20}/></td>
            <td><Line values={r.closes}/></td>
            <td>{r.trend?({up:"偏強",down:"偏弱",mixed:"分歧"})[r.trend]:"—"}
              {r.unusual && <small className={styles.warn}>異常波動</small>}</td>
            <td>{fmt(r.low_20)} – {fmt(r.high_20)}</td>
            <td>{r.as_of??"—"}<small className={r.status!=="current"||r.invalid_ohlc?styles.warn:undefined}>
              {status[r.status]}{r.status!=="current" && r.expected && " · 應至 "+r.expected}
              {r.invalid_ohlc>0 && " · "+r.invalid_ohlc+" 筆 K 線受限"}</small></td>
          </tr>;
        })}</tbody></table>
      </div>
      <div className={styles.note}>本組 {shown.filter(r=>r.status==="current").length}/{shown.length} 項收盤資料當期 ·
        {" "}快照 {new Date(board.generated_at).toLocaleString("zh-TW")} · 來源 {[...new Set(shown.map(r=>r.provider).filter(Boolean))].join("、")}</div>
      <details><summary>怎麼讀這張表</summary>
        <p>以最近 21 筆可用收盤價比較。5 期和 20 期同漲為偏強，同跌為偏弱，其他列分歧。末期漲跌幅偏離前 19 期平均至少兩個標準差時標記異常。資料不足或過期時不判方向。</p>
        <p>外匯只用通過核對的收盤價，開高低資料不一致時標示 K 線受限。近月換月、休市及資料缺口可能影響比較。各列圖形各自縮放。此表不產生交易建議。</p>
      </details>
    </>}
  </details>;
}
