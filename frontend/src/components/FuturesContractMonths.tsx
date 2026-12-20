"use client";

import { useEffect, useState } from "react";
import { fetchJson } from "@/lib/api";

type Months = {
  symbol: string; trade_date: string | null; expected_date: string; front_month: string | null;
  status: string; quality: string;
  rows: {
    contract_month: string; close_price: number | null; settlement_price: number | null;
    close_spread: number | null; settlement_spread: number | null;
    total_volume: number | null; open_interest: number | null;
  }[];
};
const display = (n: number | null) => n?.toLocaleString("zh-TW") ?? "—";

export function FuturesContractMonths({ symbol }: {symbol: string}) {
  const [data, setData] = useState<Months | null>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    fetchJson<Months>(`/api/market/tw-futures/${encodeURIComponent(symbol)}/contract-months`, {},
      {signal: controller.signal}).then(result => {
        if (!controller.signal.aborted) setData(result.symbol === symbol ? result : null);
      }).catch(() => { if (!controller.signal.aborted) setData(null); });
    return () => controller.abort();
  }, [symbol, retry]);
  return <section className="border border-omi-border-subtle bg-omi-surface px-5 py-4 text-sm text-omi-text-strong">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <h3 className="font-bold">{symbol} 分月比較</h3>
      <button className="text-xs underline" onClick={() => { setData(undefined); setRetry(n => n+1); }}>重新讀取</button>
    </div>
    {!data ? <p role="status">{data === null ? "無法讀取分月資料" : "讀取中…"}</p> : <>
      <p className="mt-1 text-xs text-omi-text-muted">期交所日報　{data.trade_date ?? "無資料"}　
        {data.status !== "current" && <span className="text-omi-warning">應有 {data.expected_date}　</span>}
        {data.quality === "complete" ? "已收錄欄位齊全" : data.quality === "partial" ? "部分資料" : "缺少合約日線"}
      </p>
      {data.rows.length > 0 && <>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full whitespace-nowrap text-right text-xs leading-7 tabular-nums">
            <thead><tr>{["合約月","結算","結算差","收盤","收盤差","成交量","未平倉"].map(title =>
              <th className="px-2 first:text-left" key={title}>{title}</th>)}</tr></thead>
            <tbody>{data.rows.map(row => <tr key={row.contract_month} className="border-t border-omi-border-subtle">
              <th scope="row" className="px-2 text-left">{row.contract_month}</th>
              {[row.settlement_price, row.settlement_spread, row.close_price, row.close_spread, row.total_volume, row.open_interest]
                .map((value, i) => <td key={i} className="px-2">{display(value)}</td>)}
            </tr>)}</tbody>
          </table>
        </div>
        <p className="mt-1 text-xs text-omi-text-muted">價差為各月減去已收錄最近月 {data.front_month} 的同類價格，單位為點。量與未平倉以口計。未核對全部掛牌月份。</p>
      </>}
    </>}
  </section>;
}
