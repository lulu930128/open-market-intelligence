"use client";

import { useState } from "react";
import { ApiError, fetchJson, requestJson } from "@/lib/api";
import styles from "./ExitPlans.module.css";
import side from "./OrderSide.module.css";

type Target = { quantity: number; limit_price: string };
type Spec = {
  plan_id: string;
  account_ref: string;
  symbol: string;
  market?: "US";
  settlement_mode?: "MUT" | "TWD";
  venue: "TWSE" | "TPEX" | "US";
  lot: "Common" | "Odd" | "Shares";
  position_type: "cash" | "short_selling";
  quantity: number;
  entry_limit: string | null;
  position_id: string | null;
  stop_loss: string | null;
  after_tp1_stop?: string | null;
  valid_from: string;
  valid_until: string | null;
  until_cancelled: boolean;
  targets: Target[];
  research_id?: string | null;
};
type Receipt = {
  request_id: string;
  action: string;
  expected_revision: number;
  expected_digest: string;
  outcome: string;
  plan?: Spec;
  reason?: string;
};
type Plan = {
  effective_stop_loss?: string | null;
  plan: Spec;
  created_spec: Spec;
  managed_quantity_upper: number | null;
  stop_monitoring_ready: boolean;
  stop_monitoring_evidence?: {
    qualified_within_5s?: boolean;
    quote_lot?: "Common" | "Odd" | "Shares";
    execution_lot?: "Common" | "Odd" | "Shares";
  };
  tp_working_quantity: number;
  revision: number;
  digest: string;
  state: string;
  entry_state: string;
  entry_filled: number;
  entry_reserved: number;
  entry_remaining: number;
  managed_quantity: number | null;
  protection_enabled: boolean;
  protection_ready: boolean;
  archived: boolean;
  has_outstanding_orders: boolean;
  history_only?: boolean;
  stop_triggered: boolean;
  requests: Receipt[];
  reasons: string[];
  orders: {
    execution_id: string;
    purpose: string;
    action: string;
    condition: string;
    price: string;
    quantity: number;
    filled_shares: number | null;
    state: string;
    submit_stage: string;
    cancel_stage: string | null;
    reconcile_required: boolean;
    trade_date?: string;
    rod_expired?: boolean;
    rod_local_release?: boolean;
    terminal_proven?: boolean;
    rollover_fill_gap?: string | null;
    fills: unknown[];
  }[];
};
type Position = Pick<Spec, "symbol" | "position_type"> & {
  position_id: string;
  disputed_quantity: number | null;
  last_verified_quantity: number | null;
  broker_reported_quantity: number | null;
  broker_raw_quantity?: number | null;
  included_sell_quantity?: number;
  managed_quantity: number | null;
  unmanaged_quantity: number | null;
  open_order_reserved_quantity: number | null;
  executable_quantity: number | null;
  state: string;
  reconciliation_status: string;
  unmanaged_state: string | null;
};
type Catalog = {
  after_tp1_supported?: boolean;
  contract: string;
  market?: "TW" | "US";
  account_ref: string | null;
  positions: Position[];
  plans: Plan[];
};
const base = "/api/research/conditional-candidates/trade-plans";
const labels = {
  arm: "確認授權",
  pause: "暫停進場",
  resume: "恢復進場",
  cancel: "取消進場",
  delete: "封存",
  "enable-protection": "啟用保護",
  "disable-protection": "停用保護",
  revise: "確認修改",
};
type Action = keyof typeof labels;
type Pending = {
  pid: string;
  action: Action | "create";
  body: Record<string, unknown>;
};
const pendingKey = (prefix: string, account: string, pid: string) =>
  [prefix, encodeURIComponent(account), encodeURIComponent(pid)].join("/");
function storedPending(prefix: string, account: string) {
  return Object.fromEntries(
    Object.keys(localStorage)
      .filter((k) => k.startsWith(pendingKey(prefix, account, "")))
      .map((k) => [k, localStorage.getItem(k)!]),
  );
}
const num = (v: number | null) => v ?? "未知";
function sameSpec(a: Spec, b: Spec) {
  const fields = [
    "plan_id",
    "account_ref",
    "symbol",
    "venue",
    "market",
    "settlement_mode",
    "lot",
    "position_type",
    "quantity",
    "entry_limit",
    "position_id",
    "stop_loss",
    "after_tp1_stop",
    "valid_from",
    "valid_until",
    "until_cancelled",
    "research_id",
  ] as const;
  return (
    fields.every((k) => (a[k] ?? null) === (b[k] ?? null)) &&
    a.targets.length === b.targets.length &&
    a.targets.every(
      (t, i) =>
        t.quantity === b.targets[i].quantity &&
        t.limit_price === b.targets[i].limit_price,
    )
  );
}
function terms(p: Spec) {
  return [
    p.symbol,
    [p.venue, p.settlement_mode].filter(Boolean).join(" / "),
    p.position_type === "cash" ? "現股" : "融券",
    p.lot,
    p.quantity + " 股",
    p.position_id ? "既有持倉 " + p.position_id : "進場限價 " + p.entry_limit,
    p.valid_from +
      " 至 " +
      (p.until_cancelled ? "取消為止" : (p.valid_until ?? "含首日七天")),
    "停損 " + (p.stop_loss ?? "未設定"),
    ...(p.after_tp1_stop ? ["TP1 全數成交後保護價 " + p.after_tp1_stop] : []),
    "停利 " +
      (p.targets.map((t) => t.quantity + " 股 × " + t.limit_price).join("、") ||
        "未設定"),
  ].join(" · ");
}

export default function TradePlans() {
  const [market, setMarket] = useState<"TW" | "US">("TW");
  return <><label>交易計畫市場 <select value={market} onChange={e => setMarket(e.target.value as "TW" | "US")}>
    <option value="TW">台股</option><option value="US">美股</option>
  </select></label><MarketPlans key={market} market={market} /></>;
}
function MarketPlans({ market }: { market: "TW" | "US" }) {
  const us = market === "US";
  const prefix = us ? "omi.us.trade.pending.v1" : "omi.tw.trade.pending.v1";
  const storageKey = (account: string, pid: string) => pendingKey(prefix, account, pid);
  const pendingFor = (account: string) => storedPending(prefix, account);
  const scoped = (path: string) => us ? path + "?market=US" : path;
  const [data, setData] = useState<Catalog>();
  const [readAt, setReadAt] = useState("");
  const [draft, setDraft] = useState<Spec>();
  const [editing, setEditing] = useState<Plan>();
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [archive, setArchive] = useState(false);

  async function read() {
    setBusy(true);
    setError("");
    try {
      const next = await fetchJson<Catalog>(scoped(base));
      if (next.market !== market || next.contract !== "omi.trade-plans.v1" ||
          next.plans.some(p => (p.plan.market ?? "TW") !== market)) {
        throw new Error("TRADE_SCOPE_MISMATCH");
      }
      setData(next);
      setReadAt(new Date().toLocaleString("zh-TW", { hour12: false }));
      if (editing && next.plans.some(p => p.plan.plan_id === editing.plan.plan_id && p.history_only)) {
        setEditing(undefined);
        setDraft(undefined);
      }
      const account = next.account_ref ?? "";
      const legacy = sessionStorage.getItem(prefix);
      if (legacy) {
        const old: Pending = JSON.parse(legacy);
        const owner =
          old.body.account_ref ??
          next.plans.find((p) => p.plan.plan_id === old.pid)?.plan.account_ref;
        if (
          owner === account &&
          !localStorage.getItem(storageKey(account, old.pid))
        ) {
          localStorage.setItem(storageKey(account, old.pid), legacy);
          sessionStorage.removeItem(prefix);
        }
      }
      for (const [key, raw] of Object.entries(pendingFor(account))) {
        const pending: Pending = JSON.parse(raw);
        const plan = next.plans.find(
          (p) =>
            p.plan.account_ref === account && p.plan.plan_id === pending.pid,
        );
        const matched =
          pending.action === "create"
            ? !!plan && sameSpec(plan.created_spec, pending.body as Spec)
            : plan?.requests.some(
                (r) =>
                  r.request_id === pending.body.request_id &&
                  r.action === pending.action &&
                  r.outcome === "APPLIED" &&
                  (pending.action !== "revise" ||
                    (!!r.plan &&
                      sameSpec(r.plan, pending.body.plan as Spec) &&
                      r.reason === pending.body.reason)) &&
                  r.expected_revision === pending.body.expected_revision &&
                  r.expected_digest === pending.body.expected_digest,
              );
        if (matched && localStorage.getItem(key) === raw) {
          localStorage.removeItem(key);
          if (draft?.plan_id === pending.pid) {
            setDraft(undefined);
            setEditing(undefined);
          }
        }
      }
      setUnknown(pendingFor(account));
    } catch (e) {
      // A failed refresh cannot leave the previous account's controls actionable.
      setData(undefined);
      setError("持倉與計畫讀取失敗，請重新讀取後再操作。" + String(e));
    } finally {
      setBusy(false);
    }
  }

  async function submit(action: Pending["action"], p?: Plan, reason?: string) {
    if (busy) return;
    const spec = action === "revise" || !p ? draft! : p.plan;
    const pid = spec.plan_id;
    const key = storageKey(spec.account_ref, pid);
    if (spec.account_ref !== data?.account_ref || localStorage.getItem(key)) {
      await read();
      return;
    }
    if (
      action !== "create" &&
      !window.confirm(
        [
          labels[action],
          terms(spec),
          "帳戶 " + spec.account_ref,
          "版本 " + p!.revision + " · " + p!.digest,
          reason,
          "授權後可能自動送出每日限價單。暫停、取消或封存會撤剩餘進場，保留已成交保護。停用保護會撤自有保護單。撤單期間仍可能成交。",
        ].join("\n"),
      )
    )
      return;
    const body = p
      ? {
          request_id: crypto.randomUUID(),
          expected_revision: p.revision,
          expected_digest: p.digest,
          ...(action === "revise" ? { plan: spec, reason } : {}),
        }
      : { ...spec };
    const raw = JSON.stringify({ pid, action, body });
    localStorage.setItem(key, raw);
    setUnknown(pendingFor(spec.account_ref));
    setBusy(true);
    setError("");
    try {
      const applied = await requestJson<Plan>(
        scoped(action === "create" ? base : base + "/" + encodeURIComponent(pid) + "/" + action),
        { method: "POST", body: JSON.stringify(body) },
      );
      if (us && applied?.plan?.market !== "US") throw new Error("TRADE_SCOPE_MISMATCH");
      await read();
    } catch (e) {
      if (
        e instanceof ApiError &&
        [409, 422].includes(e.status ?? 0) &&
        !/UNKNOWN|UNAVAILABLE/.test(e.code ?? "")
      ) {
        if (localStorage.getItem(key) === raw) localStorage.removeItem(key);
        setUnknown(pendingFor(spec.account_ref));
      }
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  function start(pos?: Position) {
    if (!data?.account_ref) return;
    setEditing(undefined);
    setDraft({
      account_ref: data.account_ref,
      plan_id: crypto.randomUUID(),
      symbol: pos?.symbol ?? "",
      ...(us ? {market: "US" as const, settlement_mode: "MUT" as const} : {}),
      venue: us ? "US" : "TWSE",
      position_type: pos?.position_type ?? "cash",
      lot: us ? "Shares" : "Common",
      quantity: pos?.unmanaged_quantity ?? (us ? 1 : 1000),
      entry_limit: pos ? null : "",
      position_id: pos?.position_id ?? null,
      stop_loss: null,
      targets: [],
      valid_from: "",
      valid_until: null,
      until_cancelled: false,
    });
  }
  const locked = busy || !data;
  const blocked = (spec: Spec) =>
    locked ||
    spec.account_ref !== data?.account_ref ||
    !!unknown[storageKey(spec.account_ref, spec.plan_id)];
  return (
    <section className={styles.section} aria-label={us ? "美股交易計畫" : "台股交易計畫"}>
      <h2>{us ? "美股" : "台股"}交易計畫與券商持倉</h2>
      <p>
        固定限價 ROD，期限只管進場。{us ? "美股交易日台灣時間 18:00 起可預掛進場及停利。正常盤收盤滿一小時，已受理且無成交疑義的日單在 OMI 釋放未成交餘量。停損只由正常盤合格成交觸發，以美元限價賣出，可能無法成交。" : "停損以合格成交觸發，按跌停賣出或漲停回補，可能無法成交。"}
      </p>
      <div className={styles.actions}>
        <button disabled={busy} onClick={read}>
          讀取持倉與計畫
        </button>
        <button disabled={locked || !data?.account_ref} onClick={() => start()}>
          新增進場草稿
        </button>
      </div>
      {error && (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      )}
      {Object.entries(unknown).map(([k, raw]) => (
        <div key={k} role="alert">
          控制結果待核對，請讀取原回執，勿重送。<pre>{raw}</pre>
        </div>
      ))}
      {data && (
        <>
          <p>
            帳戶 <code>{data.account_ref ?? "未連線"}</code>
            {" · "}讀取時間 {readAt}（手動更新）
          </p>
          {data.positions.some(x => x.broker_reported_quantity == null && x.state === "RECONCILING") && (
            <p role="status">部分庫存尚未核對，未知股數不代表已清倉。上次股數僅供參考。</p>
          )}
          <div className={styles.tableWrap}>
            <table>
              <thead>
                <tr>
                  {[
                    "部位",
                    us ? "核對後持股" : "券商股數",
                    "可確認管理",
                    "待對帳",
                    "未分配",
                    "委託佔用",
                    "可執行上限",
                    "對帳與管理",
                  ].map((x) => (
                    <th key={x}>{x}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.positions.map((x) => (
                  <tr key={x.position_id}>
                    <td>
                      {x.symbol} {x.position_type}
                    </td>
                    <td>
                      {num(x.broker_reported_quantity)}
                      {us && !!x.included_sell_quantity && (
                        <small>
                          （券商回報 {num(x.broker_raw_quantity ?? null)} 股，另有
                          {x.included_sell_quantity} 股已掛賣）
                        </small>
                      )}
                      {x.broker_reported_quantity == null &&
                        "（上次 " + num(x.last_verified_quantity) + "）"}
                    </td>
                    <td>{num(x.managed_quantity)}</td>
                    <td>{num(x.disputed_quantity)}</td>
                    <td>{num(x.unmanaged_quantity)}</td>
                    <td>{num(x.open_order_reserved_quantity)}</td>
                    <td>{num(x.executable_quantity)}</td>
                    <td>
                      {x.reconciliation_status} · {x.state}{" "}
                      {x.unmanaged_state && "未分配部分等待規劃，保護關閉"}
                      {!!x.unmanaged_quantity &&
                        x.position_type !== ("margin" as string) && (
                          <button disabled={locked} onClick={() => start(x)}>
                            規劃持倉
                          </button>
                        )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <label>
            <input
              type="checkbox"
              checked={archive}
              onChange={(e) => setArchive(e.target.checked)}
            />
            顯示歷史與封存
          </label>
          {data.plans
            .filter(
              (p) =>
                archive ||
                (!p.history_only && (!p.archived || p.protection_enabled ||
                  p.has_outstanding_orders || p.managed_quantity_upper !== 0 || !!p.managed_quantity)),
            )
            .map((p) => (
              <article className={styles.order} key={p.plan.plan_id}>
                <strong style={{ overflowWrap: "anywhere" }}>
                  {terms(p.plan)}
                </strong>
                {p.history_only ? (
                  <p><strong>已結束・僅供查閱</strong> · 進場已成交 {p.entry_filled} 股</p>
                ) : (
                  <>
                    <p>
                      {p.state} · {p.entry_state} · 已成交 {p.entry_filled} · 佔用{" "}
                      {p.entry_reserved} · 未掛 {p.entry_remaining} · 管理{" "}
                      {num(p.managed_quantity)} 至 {num(p.managed_quantity_upper)}
                    </p>
                    <p>
                      保護規則{p.protection_enabled ? "開啟" : "關閉"}
                      {p.plan.after_tp1_stop && <span> · 目前觸發價 {p.effective_stop_loss ?? "待確認"} · TP1 全數成交後 {p.plan.after_tp1_stop}</span>}
                      {p.protection_enabled && p.managed_quantity === 0 && "（目前未管理任何股數）"}
                      {" · "}已掛停利 {num(p.tp_working_quantity)} 股{" · "}
                      <strong>{p.stop_triggered ? "停損已觸發" : !p.plan.stop_loss ? "未設定停損" :
                        p.stop_monitoring_ready ? "停損監看就緒" : "停損監看未就緒"}</strong>
                      {p.reasons.includes("SESSION_UNAVAILABLE") && "（交易連線尚不可用）"}
                      {p.reasons.includes("STOP_TICK_UNQUALIFIED") && "（尚無符合條件的成交）"}
                      {p.plan.stop_loss && !p.stop_triggered && p.stop_monitoring_ready &&
                        p.stop_monitoring_evidence?.qualified_within_5s === false &&
                        "（讀取時沒有 5 秒內的合格成交）"}
                      {" "}{p.reasons.join("、")}
                    </p>
                    {p.plan.stop_loss && (
                      <p>
                        停損行情{" "}
                        {p.stop_monitoring_evidence?.quote_lot === "Common"
                          ? "整股成交"
                          : p.stop_monitoring_evidence?.quote_lot === "Odd"
                            ? "零股成交"
                            : p.stop_monitoring_evidence?.quote_lot === "Shares" ? "美股正常盤成交" : "未提供"}
                        {" · "}計畫委託{" "}
                        {(p.stop_monitoring_evidence?.execution_lot ?? p.plan.lot) ===
                        "Odd"
                          ? "零股"
                          : us ? "股" : "整股"}
                      </p>
                    )}
                    <div className={styles.actions}>
                      <button
                        disabled={blocked(p.plan)}
                        onClick={() => {
                          setEditing(p);
                          setDraft(p.plan);
                        }}
                      >
                        修改規格
                      </button>
                      {(Object.keys(labels) as Action[])
                        .filter(
                          (a) =>
                            a !== "revise" &&
                            (a === "arm"
                              ? p.state === "DRAFT"
                              : a === "resume"
                                ? p.state === "PAUSED"
                                : a === "pause"
                                  ? p.state === "ARMED"
                                  : a === "delete"
                                    ? !p.archived
                                    : a === "cancel"
                                      ? !p.archived && p.state !== "CANCELLED"
                                      : p.state !== "DRAFT" &&
                                        (a === "disable-protection") ===
                                          p.protection_enabled),
                        )
                        .map((a) => (
                          <button
                            key={a}
                            disabled={blocked(p.plan)}
                            onClick={() => submit(a, p)}
                          >
                            {labels[a]}
                          </button>
                        ))}
                    </div>
                  </>
                )}
                {p.orders.map((o) => (
                  <p key={o.execution_id}>
                    <b
                      className={[
                        side.value,
                        o.action === "Buy" ? side.buy : side.sell,
                      ].join(" ")}
                    >
                      {o.action === "Buy" ? "買進" : "賣出"}
                    </b>{" "}
                    {o.condition} {o.purpose} {o.quantity} 股 × {o.price} ·{" "}
                    {o.rod_local_release && "最後回報 "}{o.state} · 成交 {num(o.filled_shares)} · {o.submit_stage}{" "}
                    {o.cancel_stage}{" "}
                    {o.rod_expired ? (
                      <>
                        {o.trade_date} ROD 已到期
                        {o.rollover_fill_gap
                          ? "，待對帳"
                          : o.rod_local_release
                            ? "，OMI 已釋放未成交餘量，券商終態未確認"
                            : o.reconcile_required && !o.terminal_proven
                              ? "，歷史終態未確認"
                              : null}
                      </>
                    ) : (
                      o.reconcile_required && "待對帳"
                    )}
                  </p>
                ))}
                <details>
                  <summary>版本 {p.revision}、回執與成交明細</summary>
                  <pre>{JSON.stringify(p, null, 2)}</pre>
                </details>
              </article>
            ))}
        </>
      )}
      {draft && (
        <form
          key={draft.plan_id}
          onSubmit={(e) => {
            e.preventDefault();
            void submit(
              editing ? "revise" : "create",
              editing,
              String(new FormData(e.currentTarget).get("reason") ?? ""),
            );
          }}
        >
          <fieldset disabled={blocked(draft)}>
            <legend>{editing ? "修改完整規格" : "建立未授權草稿"}</legend>
            <div className={styles.grid}>
              <label>
                代號
                <input
                  required
                  readOnly={!!draft.position_id}
                  value={draft.symbol}
                  onChange={(e) =>
                    setDraft({ ...draft, symbol: e.target.value })
                  }
                />
              </label>
              <label>
                市場
                <select
                  value={draft.venue}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      venue: e.target.value as Spec["venue"],
                    })
                  }
                >
                  {us ? <option>US</option> : <><option>TWSE</option><option>TPEX</option></>}
                </select>
              </label>
              <label>
                方向
                <select
                  disabled={!!draft.position_id}
                  value={draft.position_type}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      position_type: e.target.value as Spec["position_type"],
                    })
                  }
                >
                  <option value="cash">現股做多</option>
                  {!us && <option value="short_selling">融券放空</option>}
                </select>
              </label>
              <label>
                單位
                <select
                  value={draft.lot}
                  onChange={(e) =>
                    setDraft({ ...draft, lot: e.target.value as Spec["lot"] })
                  }
                >
                  {us ? <option value="Shares">股</option> : <><option value="Common">整股</option><option value="Odd">零股</option></>}
                </select>
              </label>
              {us && <label>交割幣別<select value={draft.settlement_mode} disabled={!!editing}
                onChange={e => setDraft({...draft, settlement_mode: e.target.value as "MUT" | "TWD"})}>
                <option>MUT</option><option>TWD</option></select></label>}
              <label>
                目標股數
                <input
                  required
                  type="number"
                  min="1"
                  value={draft.quantity}
                  onChange={(e) =>
                    setDraft({ ...draft, quantity: Number(e.target.value) })
                  }
                />
              </label>
              {!draft.position_id && (
                <label>
                  進場限價
                  <input
                    required
                    value={draft.entry_limit ?? ""}
                    onChange={(e) =>
                      setDraft({ ...draft, entry_limit: e.target.value })
                    }
                  />
                </label>
              )}
              <label>
                起日
                <input
                  required
                  type="date"
                  value={draft.valid_from}
                  onChange={(e) =>
                    setDraft({ ...draft, valid_from: e.target.value })
                  }
                />
              </label>
              <label>
                截止日（留空預設七天）
                <input
                  type="date"
                  disabled={draft.until_cancelled}
                  value={draft.valid_until ?? ""}
                  onChange={(e) =>
                    setDraft({ ...draft, valid_until: e.target.value || null })
                  }
                />
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={draft.until_cancelled}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      until_cancelled: e.target.checked,
                      valid_until: null,
                    })
                  }
                />
                直到取消
              </label>
              <label>
                停損觸發價
                <input
                  value={draft.stop_loss ?? ""}
                  onChange={(e) =>
                    setDraft({ ...draft, stop_loss: e.target.value || null })
                  }
                />
              </label>
            </div>
            {!draft.position_id && data?.after_tp1_supported && <label>TP1 全數成交後的結構保護價（選填）
              <input value={draft.after_tp1_stop ?? ""} disabled={!!editing && editing.state !== "DRAFT"}
                onChange={e => setDraft({ ...draft, after_tp1_stop: e.target.value || null })} />
              需介於進場限價與 TP1 之間，且 TP1 後仍有剩餘股數。授權後固定，未設定則沿用原停損。
            </label>}
            {draft.targets.map((t, i) => (
              <div key={i} className={styles.actions}>
                <label>
                  TP{i+1} 停利股數
                  <input
                    required
                    type="number"
                    min="1"
                    value={t.quantity}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        targets: draft.targets.map((x, j) =>
                          i === j
                            ? { ...x, quantity: Number(e.target.value) }
                            : x,
                        ),
                      })
                    }
                  />
                </label>
                <label>
                  停利限價
                  <input
                    required
                    value={t.limit_price}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        targets: draft.targets.map((x, j) =>
                          i === j ? { ...x, limit_price: e.target.value } : x,
                        ),
                      })
                    }
                  />
                </label>
                <button
                  type="button"
                  onClick={() =>
                    setDraft({
                      ...draft,
                      targets: draft.targets.filter((_, j) => i !== j),
                    })
                  }
                >
                  移除此腿
                </button>
              </div>
            ))}
            <button
              type="button"
              onClick={() =>
                setDraft({
                  ...draft,
                  targets: [
                    ...draft.targets,
                    { quantity: draft.quantity, limit_price: "" },
                  ],
                })
              }
            >
              新增停利
            </button>
            {editing && (
              <label>
                修改理由
                <input required name="reason" />
              </label>
            )}
            <button>{editing ? "確認修改" : "儲存草稿"}</button>
            <button type="button" onClick={() => setDraft(undefined)}>
              放棄編輯
            </button>
          </fieldset>
        </form>
      )}
    </section>
  );
}
