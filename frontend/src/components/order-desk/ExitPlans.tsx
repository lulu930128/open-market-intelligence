"use client";

import TradePlans from "./TradePlans";
import MarketConnections from "./MarketConnections";
import Link from "next/link";
import { useRef, useState } from "react";
import { ApiError, fetchJson, requestJson } from "@/lib/api";
import styles from "./ExitPlans.module.css";
import sideStyles from "./OrderSide.module.css";

type Order = { execution_id: string; request_id: string; intent_id: string; broker_order_id: string | null;
  trade_date: string; state: string; quantity: number; filled_shares: number; reconcile_required: boolean;
  fills: { fill_id: string; quantity: number; price: string; source_time: string }[] };
type Leg = { leg_id: string; quantity: number; limit_price: string; filled_shares: number;
  remaining_shares: number; state: string; orders: Order[] };
type Plan = { contract: string; plan: { plan_id: string; symbol: string; venue: string; lot: string;
  quantity: number; cost_basis: string; valid_from: string; valid_until: string };
  digest: string; revision: number; lifecycle: string; state: string; effects_enabled: boolean;
  control_receipts: { request_id: string; action: string; digest: string; expected_revision: number }[];
  reason: string | null; legs: Leg[]; market_evidence: unknown; cash_inventory: unknown };
const base = "/api/research/conditional-candidates/exit-plans";
const stateNames: Record<string, string> = { DRAFT: "草稿，尚未啟用", ARMED: "已授權，等待派送",
  WAITING_SESSION: "等待可申報時段", WAITING_VALID_PRICE: "等待合法價格證據", CLAIMED: "已保留委託",
  SUBMITTED: "已送委託，尚未成交", PARTIALLY_FILLED: "部分成交", FILLED: "已成交",
  UNKNOWN: "結果未知，禁止重送", RECONCILING: "等待券商核對", PAUSED: "已暫停新增委託", COMPLETED: "全部成交" };

export default function ExitPlans() {
  const [plans, setPlans] = useState<Plan[]>([]);
  const [symbol, setSymbol] = useState("8227");
  const [venue, setVenue] = useState("TPEX");
  const [lot, setLot] = useState("Odd");
  const [quantity, setQuantity] = useState("300");
  const [cost, setCost] = useState("199");
  const [from, setFrom] = useState("");
  const [until, setUntil] = useState("");
  const [legs, setLegs] = useState([{ quantity: "100", price: "229" }, { quantity: "100", price: "239" }, { quantity: "100", price: "246" }]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const [uncertainIdentity, setUncertainIdentity] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [confirm, setConfirm] = useState<string | null>(null);
  const request = useRef<{ id: string; action: string; plan: string; digest: string; revision: number } | null>(null);
  const draftId = useRef<string | null>(null);

  const draftPayload = useRef<Record<string, unknown> | null>(null);
  const total = legs.reduce((sum, leg) => sum + Number(leg.quantity), 0);
  const quantityValid = legs.every(leg => Number.isInteger(Number(leg.quantity)) && Number(leg.quantity) > 0)
    && Number.isInteger(Number(quantity)) && total === Number(quantity);

  async function read(reconcile = false) {
    setBusy(true);
    try {
      const result = await fetchJson<{ plans: Plan[] }>(base);
      setPlans(result.plans); setLoaded(true); setError("");
      if (reconcile) {
        const pending = request.current;
        const expected = draftPayload.current;
        const matched = pending ? result.plans.some(p => p.plan.plan_id === pending.plan
          && p.control_receipts?.some(r => r.request_id === pending.id && r.action === pending.action
            && r.digest === pending.digest && r.expected_revision === pending.revision))
          : Boolean(expected && result.plans.some(p => p.plan.plan_id === draftId.current
            && Object.entries(expected).every(([key, value]) => JSON.stringify((p.plan as unknown as Record<string, unknown>)[key]) === JSON.stringify(value))));
        if (matched) {
          setUncertain(false); setUncertainIdentity(""); request.current = null;
          draftId.current = null; draftPayload.current = null;
        } else setError("尚未讀回符合原識別碼的操作結果；維持鎖定，請保留診斷資料核對。");
      }
    } catch (cause) { setError(cause instanceof Error ? cause.message : "計畫讀取失敗"); }
    finally { setBusy(false); }
  }
  async function mutate(path: string, body?: unknown) {
    setBusy(true); setError("");
    if (path === base) draftPayload.current = body as Record<string, unknown>;
    try {
      await requestJson(path, { method: "POST", ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
      request.current = null; setConfirm(null);
      if (path === base) { draftId.current = null; draftPayload.current = null; }
      await read();
    } catch (cause) {
      const knownRejection = cause instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(cause.status ?? 0)
        && !/UNKNOWN|UNAVAILABLE/.test(cause.code ?? "");
      if (knownRejection) {
        request.current = null;
        setError(`${cause.message}。本次要求已被拒絕，請修正輸入或讀取最新版本後再確認。`);
      } else {
        setUncertainIdentity(JSON.stringify({ path, request: request.current, draft_id: draftId.current }, null, 2));
        setUncertain(true);
        setError(`${cause instanceof Error ? cause.message : "操作結果未知"}。請保留下方識別碼並核對原操作，勿換 ID 重送。`);
      }
    } finally { setBusy(false); }
  }
  function consent(plan: Plan, action: "arm" | "pause") {
    request.current ??= { id: crypto.randomUUID(), action, plan: plan.plan.plan_id, digest: plan.digest, revision: plan.revision };
    return mutate(`${base}/${encodeURIComponent(plan.plan.plan_id)}/${action}`, {
      request_id: request.current.id, expected_revision: plan.revision, expected_digest: plan.digest,
    });
  }

  return <main className={styles.page}>
    <header className={styles.header}><div><h1>持股退出計畫</h1><p>固定限價、固定股數；每日委託與成交分開核對。</p></div>
      <Link href="/order-desk">返回交易工作台</Link></header>
    <MarketConnections />
    <TradePlans />
    <p className={styles.notice}>新計畫預設關閉。啟用後，每個合法交易日於可申報時段預掛 ROD；限價未觸及也會送出委託。缺少當日官方價格證據、可用庫存或前日終結證據時會等待。</p>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    <section className={styles.section} aria-labelledby="create-title"><h2 id="create-title" className={`${sideStyles.direction} ${sideStyles.sell}`}>建立賣出計畫草稿</h2>
      <form onSubmit={event => {
        event.preventDefault(); draftId.current ??= `held-${crypto.randomUUID()}`;
        void mutate(base, { plan_id: draftId.current, symbol, venue, lot, quantity: Number(quantity), cost_basis: cost,
          valid_from: from, valid_until: until, mode: "AUTO_PLACE_LIMIT", legs: legs.map((leg, index) => ({
            leg_id: `target-${index + 1}`, quantity: Number(leg.quantity), limit_price: leg.price })) });
      }}><fieldset disabled={busy || uncertain}><div className={styles.grid}>
        <label>股票代號<input required value={symbol} onChange={e => setSymbol(e.target.value)} /></label>
        <label>市場<select value={venue} onChange={e => setVenue(e.target.value)}><option value="TPEX">上櫃</option><option value="TWSE">上市</option></select></label>
        <label>委託單位<select value={lot} onChange={e => {
          setLot(e.target.value); setQuantity(e.target.value === "Common" ? "1000" : "300");
          setLegs(e.target.value === "Common" ? [{ quantity: "1000", price: "229" }] : [{ quantity: "100", price: "229" }, { quantity: "100", price: "239" }, { quantity: "100", price: "246" }]);
        }}><option value="Odd">盤中零股</option><option value="Common">整股一張，單筆賣出</option></select></label>
        <label>計畫總股數<input required type="number" min="1" max="1000" step="1" value={quantity} onChange={e => setQuantity(e.target.value)} readOnly={lot === "Common"} /></label>
        <label>自填平均成本<input required inputMode="decimal" value={cost} onChange={e => setCost(e.target.value)} /></label>
        <label>起始交易日期<input required type="date" value={from} onChange={e => setFrom(e.target.value)} /></label>
        <label>最後有效日期<input required type="date" value={until} min={from} onChange={e => setUntil(e.target.value)} /></label>
      </div><p>成本只供記錄；持股及可賣上限以券商讀回為準。</p>
        {legs.map((leg, index) => <div className={styles.legForm} key={index}>
          <label>第 {index + 1} 筆限價<input required inputMode="decimal" value={leg.price} onChange={e => setLegs(legs.map((v, i) => i === index ? { ...v, price: e.target.value } : v))} /></label>
          <label>股數<input required type="number" min="1" step="1" value={leg.quantity} readOnly={lot === "Common"} onChange={e => setLegs(legs.map((v, i) => i === index ? { ...v, quantity: e.target.value } : v))} /></label>
          {lot === "Odd" && legs.length > 1 && <button type="button" onClick={() => setLegs(legs.filter((_, i) => i !== index))}>移除此筆</button>}
        </div>)}
        {lot === "Odd" && <button type="button" disabled={legs.length >= 20} onClick={() => setLegs([...legs, { quantity: "1", price: "229" }])}>新增固定股數目標</button>}
        <p role="status"><span className={`${sideStyles.value} ${sideStyles.sell}`}>賣出合計 {total} 股 ／ 計畫 {quantity} 股</span>{quantityValid ? "，股數相符" : "；每筆須為正整數，合計必須等於計畫股數"}</p>
        <button type="submit" className={`${sideStyles.action} ${sideStyles.sell}`} aria-busy={busy} disabled={!quantityValid}>儲存賣出草稿（未啟用）</button>
      </fieldset></form></section>
    <section aria-labelledby="plans-title"><div className={styles.header}><h2 id="plans-title">計畫與券商讀回</h2><button disabled={busy} onClick={() => void read()}>讀取計畫</button></div>
      {!loaded && <p>按「讀取計畫」查看目前 Native Journal 中的計畫。</p>}
      {loaded && plans.length === 0 && <p>目前沒有計畫。</p>}
      {plans.map(plan => <article className={styles.section} key={plan.plan.plan_id}>
        <div className={styles.header}><h3>{plan.plan.symbol} · <span className={`${sideStyles.direction} ${sideStyles.sell}`}>賣出 {plan.plan.quantity} 股</span> · 成本 {plan.plan.cost_basis}</h3><strong>{stateNames[plan.state] ?? plan.state}</strong></div>
        <p>{plan.plan.valid_from} 至 {plan.plan.valid_until} · {plan.plan.lot === "Odd" ? "盤中零股" : "整股"}</p>
        {!plan.effects_enabled && <p className={styles.notice}>正式派送開關未啟用；本頁不能解除部署驗收限制。</p>}
        <div className={styles.tableWrap}><table><thead><tr><th>賣出限價</th><th>指定股數</th><th>已成交</th><th>剩餘</th><th>狀態</th></tr></thead>
          <tbody>{plan.legs.map(leg => <tr key={leg.leg_id}><td className={`${sideStyles.value} ${sideStyles.sell}`}>{leg.limit_price}</td><td className={`${sideStyles.value} ${sideStyles.sell}`}>{leg.quantity}</td><td>{leg.filled_shares}</td><td>{leg.remaining_shares}</td><td>{stateNames[leg.state] ?? leg.state}</td></tr>)}</tbody></table></div>
        <div className={styles.actions}>
          <button className={`${sideStyles.action} ${sideStyles.sell}`} disabled={busy || uncertain} onClick={() => void mutate(`${base}/${plan.plan.plan_id}/preview`)}>預覽賣出限價</button>
          <button className={`${sideStyles.action} ${sideStyles.sell}`} disabled={busy || uncertain || !plan.effects_enabled || plan.lifecycle === "ARMED" || plan.state === "COMPLETED"} onClick={() => setConfirm(plan.plan.plan_id)}>啟用賣出計畫</button>
          <button disabled={busy || uncertain || plan.lifecycle !== "ARMED"} onClick={() => void consent(plan, "pause")}>暫停新增委託</button>
        </div>
        {confirm === plan.plan.plan_id && <div className={`${sideStyles.summary} ${sideStyles.sell}`} role="group" aria-label="確認賣出計畫">
          <strong className={sideStyles.direction}>賣出 {plan.plan.symbol} · {plan.plan.quantity} 股</strong>
          <p className={styles.notice}>授權以上固定股數與限價在有效期間內每日預掛；UNKNOWN 不重送，前日剩餘量須先核對。暫停不會撤回已送出的委託。</p>
          <div className={styles.actions}><button className={`${sideStyles.action} ${sideStyles.sell}`} aria-busy={busy} disabled={busy || uncertain} onClick={() => void consent(plan, "arm")}>確認版本 {plan.revision} 並啟用賣出</button>
          <button onClick={() => setConfirm(null)}>返回檢查</button></div></div>}
        <details><summary>委託、成交與診斷</summary><p>計畫 ID：<code>{plan.plan.plan_id}</code></p><p>Revision {plan.revision} · Digest <code>{plan.digest}</code></p>
          {plan.legs.flatMap(leg => leg.orders).map(order => <div className={styles.order} key={order.execution_id}>
            <p>{order.trade_date} · 券商單號 {order.broker_order_id ?? "尚未確認"} · {order.state} · 成交 {order.filled_shares}/{order.quantity} 股</p>
            <p>Request：<code>{order.request_id}</code></p><p>Execution：<code>{order.execution_id}</code></p>
            {order.fills.map(fill => <p key={fill.fill_id}>成交 {fill.quantity} 股 × {fill.price} 元 · {fill.source_time} · <code>{fill.fill_id}</code></p>)}
          </div>)}<pre>{JSON.stringify({ reason: plan.reason, market_evidence: plan.market_evidence, cash_inventory: plan.cash_inventory }, null, 2)}</pre></details>
      </article>)}
    </section>
    {uncertain && <section className={styles.error}><p>本頁已鎖住後續變更。請先讀回並保留這次操作識別碼供核對。</p><pre>{uncertainIdentity}</pre><button disabled={busy} onClick={() => void read(true)}>核對原操作</button></section>}
  </main>;
}
