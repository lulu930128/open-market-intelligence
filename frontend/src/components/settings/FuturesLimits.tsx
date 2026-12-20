"use client";
import { useEffect, useState } from "react";
import { fetchJson, requestJson } from "@/lib/api";

const path = "/api/settings/futures-research";
type Limits = { margin_twd: number | null; loss_twd: number | null; max_contracts: number };
const fields = [
  ["margin_twd","單筆保證金上限（元）"],
  ["loss_twd","單筆計畫虧損上限（元）"],
  ["max_contracts","同時持有上限（口）"],
] as const;

export default function FuturesLimits() {
  const [value,set] = useState<Limits>();
  const [revision,reload] = useState(0);
  const [message,note] = useState("");
  const [busy,lock] = useState(false);
  useEffect(()=>{
    const c = new AbortController();
    fetchJson<Limits>(path,{}, {signal:c.signal}).then(v=>{if (!c.signal.aborted) set(v);})
      .catch(()=>{if (!c.signal.aborted) note("設定讀取失敗");});
    return ()=>c.abort();
  },[revision]);
  return <section className="p-3 text-xs leading-5 text-omi-text">
    <p>台指期與股票期貨共用。金額可留空，試算會標記待核對。只限研究，不授權交易。</p>
    {value ? <form onChange={()=>note("")} onSubmit={async e=>{
      e.preventDefault();
      const data = new FormData(e.currentTarget);
      const body = Object.fromEntries(fields.map(([key])=>[key,data.get(key) ? Number(data.get(key)) : null]));
      lock(true);
      try {
        set(await requestJson<Limits>(path,{method:"PUT",body:JSON.stringify(body)}));
        window.dispatchEvent(new Event("omi-futures-limits"));
        note("已儲存，請重新試算。");
      } catch { note("未能確認儲存，請重新讀取設定。"); }
      finally { lock(false); }
    }}>
      <fieldset disabled={busy}>
        {fields.map(([key,title])=><label key={key} className="mt-2 block">{title}
          <input type="number" className="w-full border border-omi-border bg-omi-surface p-1" name={key}
            required={key==="max_contracts"} min="1" max={key==="max_contracts"?99999:1e12}
            placeholder="未設定" defaultValue={value[key] ?? ""} />
        </label>)}
        <button className="mt-3 w-full bg-omi-control py-1 text-omi-text-inverse">儲存期貨設定</button>
      </fieldset>
    </form> : !message && "讀取中…"}
    <p role="status">{message}</p>
    {message.includes("讀取") && <button type="button" onClick={()=>{note("");set(undefined);reload(v=>v+1);}}>重新讀取</button>}
  </section>;
}
