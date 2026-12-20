"use client";
import { useEffect, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";

const path = "/api/research/trade-proposals/futures-study";
type Instruments = {
  status: string; as_of: string | null; limitations: string[];
  contracts: {code: string; shares: number | null; name?: string; mini?: boolean; initial_pct?: number}[];
  months: {contract_month: string; settlement_price: number | null}[];
};
type Result = {
  status: string; stop_loss: number; target_profit: number; reward_risk: number;
  margin_twd: number | null; margin_source: string; blocked: string[]; pending: string[];
  exit_quantity: number; limits: {margin_twd:number|null; loss_twd:number|null; max_contracts:number};
};
const controls = [
  ["entry","期貨進場價"],["stop","停損價"],["tp","單一停利價 TP"],
  ["quantity","本次口數"],["held","已持有總口數"],["broker_margin","券商每口原始保證金（元）"],
] as const;
const input = "block w-full border border-omi-border bg-omi-surface px-2 py-1 text-omi-text";
const button = "rounded border border-omi-border px-3 py-1 hover:bg-omi-surface-subtle";
const money = (v:number|null)=>v == null ? "未設定" : v.toLocaleString("zh-TW",{maximumFractionDigits:4})+" 元";

export function FuturesStudy({symbol}: {symbol:string}) {
  const [open,toggle] = useState(false);
  return <details className="my-3 border-y border-omi-border-subtle py-2 text-sm text-omi-text" onToggle={e=>toggle(e.currentTarget.open)}>
    <summary className="cursor-pointer font-semibold">{/^\d/.test(symbol) ? "股票期貨做空" : symbol} · 單一 TP 與資金試算</summary>
    {open && <Preview key={symbol} symbol={symbol}/>}
  </details>;
}

function Preview({symbol}: {symbol:string}) {
  const stock = /^\d/.test(symbol);
  const [data,setData] = useState<Instruments>();
  const [result,setResult] = useState<Result>();
  const [error,fail] = useState("");
  const [reference,setReference] = useState("");
  const [busy,setBusy] = useState(false);
  const [revision,load] = useState(0);
  const [selection,select] = useState("");
  useEffect(()=>{
    const c = new AbortController();
    const reset = ()=>setResult(undefined);
    window.addEventListener("omi-futures-limits",reset);
    fetchJson<Instruments>(path,{symbol},{signal:c.signal}).then(d=>{
      if (!c.signal.aborted) {setData(d); select(d.contracts[0]?.code ?? "");}
    }).catch(()=>{if (!c.signal.aborted) fail("合約讀取失敗，請重新讀取。");});
    return ()=>{c.abort();window.removeEventListener("omi-futures-limits",reset);};
  },[symbol,revision]);
  async function lookup(){
    setBusy(true);fail("");setReference("");setResult(undefined);
    try {
      if(stock){
        const d = await requestJson<{refresh_error:string|null}>(path+"/stock-refresh",{method:"POST"});
        if (d.refresh_error) fail("更新失敗，保留原公告。");
        setData(undefined);load(v=>v+1);
      }else{
        const d = await requestJson<{as_of:string|null;initial_twd:Record<string,number>}>(path+"/index-margin",{method:"POST"});
        setReference(d.initial_twd[symbol] ? "期交所公告 "+d.as_of+" · 每口 "+money(d.initial_twd[symbol])+"。僅供對照，請確認券商當期金額。" : "無法核對公告。");
      }
    } catch { fail("期交所資料讀取失敗。"); }
    finally {setBusy(false);}
  }
  return <div className="mt-2 space-y-2 text-xs leading-6">
    <p>僅試算，不監控、不下單。上限可在「設定 → 期貨研究上限」調整。{stock && "優先列出小型契約，請使用期貨價格，勿直接套用現股價。"}</p>
    <button type="button" className={button} disabled={busy} onClick={lookup}>{stock?"更新期交所股票期貨清單":"查期交所原始保證金公告"}</button>
    {reference && <p>{reference}</p>}
    {data && <p>資料日 {data.as_of ?? "不明"} · {({stale:"資料較舊",current:"當期日線",available:"公告可讀",not_listed:"未列入一般契約"} as Record<string,string>)[data.status] ?? "資料不足"}　{data.limitations.join(" ")}</p>}
    {data && data.contracts.length>0 && (stock || data.months.length>0) && <form key={revision}
      onChange={()=>{setResult(undefined);fail("");}}
      onSubmit={async e=>{
        e.preventDefault();
        const form = new FormData(e.currentTarget);
        const amounts = Object.fromEntries(controls.map(([k])=>[k,form.get(k) ? Number(form.get(k)) : null]));
        const body = {symbol, contract:selection, month:form.get("month"),direction:stock?"short":form.get("direction"),...amounts};
        setBusy(true);fail("");setResult(undefined);
        try { setResult(await requestJson<Result>(path,{method:"POST",body:JSON.stringify(body)})); }
        catch(err){fail(err instanceof Error ? err.message : "無法試算");}
        finally {setBusy(false);}
      }}>
      <fieldset className="grid grid-cols-2 gap-2 md:grid-cols-3" disabled={busy}>
        <label>商品<select className={input} value={selection} onChange={e=>select(e.target.value)}>
          {data.contracts.map(r=><option key={r.code} value={r.code}>{r.code} {stock ? (r.mini?"小型 ":"一般 ")+(r.shares ?? "待查")+" 股 · "+r.initial_pct+"%" : "每點 "+r.shares+" 元"}</option>)}
        </select></label>
        <label>合約月{stock ? <input className={input} required name="month" inputMode="numeric" pattern="20[0-9]{2}(0[1-9]|1[0-2])" placeholder="YYYYMM"/> :
          <select name="month" required className={input}>{data.months.map(m=><option key={m.contract_month} value={m.contract_month}>{m.contract_month} · 結算 {m.settlement_price ?? "—"}</option>)}</select>}</label>
        <label>方向<select className={input} disabled={stock} name="direction"><option value="short">空方</option><option value="long">多方</option></select></label>
        {controls.map(([name,title],i)=><label key={name}>{title}
          <input key={selection+name} className={input} type="number" name={name} min={name==="held"?0:i<3 && stock?0.0001:1}
            step={i<3 && stock?0.0001:1} required={i<4} defaultValue={name==="quantity"?1:undefined}
            placeholder={i>=4?"未知請留空":""}/>
        </label>)}
        <button className="self-end bg-omi-control py-1 text-omi-text-inverse">試算單一目標</button>
      </fieldset>
    </form>}
    {error && <p role="alert">{error}</p>}
    {result && <div role="status" className="border-l-2 border-omi-border pl-3 tabular-nums">
      <strong>{result.status==="excluded"?"超限，排除":result.status==="unverified"?"待核對":"符合輸入的研究上限"}</strong>
      <p>上限　單筆保證金 {money(result.limits.margin_twd)} · 計畫虧損 {money(result.limits.loss_twd)} · 共 {result.limits.max_contracts} 口</p>
      <p>保證金{result.margin_source==="estimate"?"（依輸入價格估算）":"（自行填入）"} {result.margin_twd==null?"待確認":money(result.margin_twd)}
       　停損風險 {money(result.stop_loss)} · 目標毛利 {money(result.target_profit)} · {result.reward_risk} R</p>
      <p>TP 到價假設全數退出 {result.exit_quantity} 口。未計稅費、滑價及跳空，實際虧損可能更大。</p>
      {[...result.blocked,...result.pending].map(msg=><p key={msg}>{msg}</p>)}
    </div>}
  </div>;
}
