"use client";

import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { deleteRequest, fetchJson, requestJson, requireJsonArray } from "@/lib/api";
import { emitDataStatusEvent } from "@/lib/dataStatusEvents";
import type { KgiPortfolioSyncRead, PortfolioHoldingRead, PortfolioMarket } from "@/types/market";

const positionLabels = { cash: "現股多單", margin: "融資多單", short_selling: "融券空單", legacy_unclassified: "舊資料，類別待確認" };
const statusLabels: Record<string, string> = {
  user_confirmed: "人工確認", observed: "券商觀測", unconfirmed: "待確認",
  not_observed: "本次未回報，保留前值", conflict: "券商與人工資料不一致",
};

type Message = { type: "success" | "error"; text: string } | null;

type Props = {
  market: PortfolioMarket;
  selectedSymbol: string | null;
  defaultCurrency: string;
  symbolPlaceholder: string;
  normalizeSymbol?: (value: string) => string;
  onSelectSymbol: (symbol: string, symbolName: string | null) => void;
  onChanged?: () => void;
};

function inputClass() {
  return "h-8 min-w-0 border border-omi-border bg-omi-surface px-2 text-xs text-omi-text outline-none transition placeholder:text-omi-text-subtle focus:border-omi-accent";
}

function buttonClass(kind: "primary" | "ghost" | "danger" = "ghost") {
  if (kind === "primary") {
    return "h-8 border border-omi-accent-border bg-omi-accent-soft px-2 text-xs font-semibold text-omi-accent transition hover:border-omi-accent hover:bg-omi-surface-subtle hover:text-omi-accent-hover disabled:cursor-not-allowed disabled:border-omi-border-subtle disabled:bg-omi-surface-strong disabled:text-omi-text-subtle";
  }
  if (kind === "danger") {
    return "h-7 border border-omi-danger-border bg-omi-danger-soft px-2 text-[10px] font-semibold text-omi-danger transition hover:bg-omi-surface disabled:cursor-not-allowed disabled:border-omi-border-subtle disabled:text-omi-text-subtle";
  }
  return "h-8 bg-omi-surface-muted px-2 text-xs font-semibold text-omi-text-muted hover:bg-omi-surface-strong disabled:cursor-not-allowed disabled:text-omi-text-subtle";
}

function parsePositiveNumber(value: string) {
  const number = Number(value.replaceAll(",", "").trim());
  return Number.isFinite(number) && number > 0 ? number : null;
}

function formatNumber(value: number | null | undefined, fractionDigits = 2) {
  if (value === null || value === undefined || !Number.isFinite(value)) return "-";
  return new Intl.NumberFormat(undefined, {
    maximumFractionDigits: fractionDigits,
  }).format(value);
}

function defaultNormalize(value: string) {
  return value.trim().toUpperCase();
}

function portfolioMarketLabel(market: PortfolioMarket) {
  return {
    tw: "台股持股",
    us: "美股持股",
    jp: "日股持股",
    kr: "韓股持股",
  }[market];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isNullableNumber(value: unknown): value is number | null {
  return value === null || (typeof value === "number" && Number.isFinite(value));
}

function isPortfolioHolding(value: unknown): value is PortfolioHoldingRead {
  if (!isRecord(value)) return false;

  return (
    typeof value.id === "number" &&
    typeof value.revision === "number" &&
    typeof value.account_ref === "string" &&
    value.quantity_unit === "SHARES" &&
    Object.hasOwn(positionLabels, String(value.position_type)) &&
    ["tw", "us", "jp", "kr"].includes(String(value.market)) &&
    typeof value.symbol === "string" &&
    value.symbol.length > 0 &&
    isNullableString(value.symbol_name) &&
    typeof value.quantity === "number" &&
    Number.isFinite(value.quantity) &&
    isNullableNumber(value.cost_amount) &&
    typeof value.currency === "string" &&
    isNullableNumber(value.average_cost) &&
    typeof value.source === "string" &&
    isNullableString(value.source_updated_at) &&
    isNullableString(value.note) &&
    isNullableString(value.tags) &&
    isNullableString(value.strategy_horizon) &&
    isNullableString(value.opened_at) &&
    typeof value.is_active === "boolean" &&
    isRecord(value.position_context) &&
    typeof value.created_at === "string" &&
    typeof value.updated_at === "string"
  );
}

type Weight = { label: string | null; weight: number | null; above_limit: boolean | null };
type Risk = {
  currency: string; positions: number; included: number; gross: number | null; net: number | null;
  budget_utilization: number | null; sectors: Weight[]; symbols: Weight[];
  last_observation_complete: boolean | null; last_observation_as_of: string | null;
  excluded: { symbol: string; reason: string }[];
  valuations: Record<string, { as_of: string | null; resolved_status: string; limitations: string[] }>;
};

function Exposure({ market }: { market: PortfolioMarket }) {
  const [result, setResult] = useState<Risk | null>(null);
  const [state, setState] = useState("");
  async function inspect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const params = Object.fromEntries(Array.from(new FormData(event.currentTarget))
      .filter(([, value]) => value !== "").map(([name, value]) => [name, Number(value)]));
    setResult(null);
    setState("讀取中…");
    try {
      const snapshot = await fetchJson<Risk>("/api/portfolio/holdings/risk", { market, ...params });
      setResult(snapshot);
      setState("");
    } catch {
      setState("無法取得風險資料，請再試一次。");
    }
  }
  const reasons: Record<string, string> = {
    unconfirmed: "未確認", currency: "幣別不符", scope_over_100: "超過 100 檔", valuation_or_side: "缺估值或方向",
  };
  return (
    <details className="pl-6 pr-2 text-xs leading-5 text-omi-text-muted">
      <summary className="cursor-pointer font-semibold">資金與產業曝險</summary>
      <form className="my-2 grid gap-1" onSubmit={inspect} onChange={() => setResult(null)}>
        <fieldset disabled={state === "讀取中…"} className="grid min-w-0 gap-1">
          <label>本市場預算（{market === "tw" ? "TWD" : "USD"}）
            <input name="budget" type="number" min="0.01" step="any" placeholder="選填" className={inputClass() + " w-full"} />
          </label>
          <div className="grid grid-cols-2 gap-1">
            {["symbol_limit", "sector_limit"].map(name => (
              <label key={name}>{name === "symbol_limit" ? "個股" : "產業"}上限 %
                <input name={name} type="number" min="0.01" max="100" step="any" placeholder="選填" className={inputClass() + " w-full"} />
              </label>
            ))}
          </div>
          <button className={buttonClass("primary")}>檢查曝險</button>
        </fieldset>
      </form>
      <div role="status">{state}</div>
      {result && <>
        <p>持股估值 {result.included} / {result.positions} 筆，僅計入可估值且已確認的部位。未含現金及掛單。</p>
        <p>最近庫存回報{result.last_observation_complete ? "完整" : "完整性未確認"} · {result.last_observation_as_of ?? "時間未知"}</p>
        {result.excluded.map((e, i) => <p key={i}>排除 {e.symbol} · {reasons[e.reason] ?? e.reason}</p>)}
        {result.gross != null && <>
          <p className="mt-2 font-semibold">{result.currency} 總曝險 {formatNumber(result.gross)} · 淨額 {formatNumber(result.net)}</p>
          {result.budget_utilization != null && <p className={result.budget_utilization > 100 ? "text-omi-danger" : ""}>
            預算使用 {formatNumber(result.budget_utilization)}% {result.budget_utilization > 100 && "超出預算"}
          </p>}
          {([["產業", result.sectors], ["個股", result.symbols]] as const).map(([title, rows]) => (
            <div key={title} className="mt-2 border-t border-omi-border">
              <p>{title}占已估總曝險</p>
              {rows.map(row => <div key={row.label ?? ""} className="flex justify-between gap-1">
                <span className="min-w-0 break-words">{row.label ?? "產業未分類"}</span>
                <span className={row.above_limit ? "text-omi-danger" : ""}>{formatNumber(row.weight)}% {row.above_limit && "超限"}</span>
              </div>)}
            </div>
          ))}
        </>}
        <details><summary>估值時間與限制</summary>
          {Object.entries(result.valuations).map(([s, q]) => <p key={s} className="break-all">{s} · {q.as_of ?? "未知"} · {q.resolved_status} {q.limitations.join(" · ")}</p>)}
        </details>
      </>}
    </details>
  );
}

export default function PortfolioHoldingsPanel({
  market,
  selectedSymbol,
  defaultCurrency,
  symbolPlaceholder,
  normalizeSymbol = defaultNormalize,
  onSelectSymbol,
  onChanged,
}: Props) {
  const [expanded, setExpanded] = useState(true);
  const [holdings, setHoldings] = useState<PortfolioHoldingRead[]>([]);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [message, setMessage] = useState<Message>(null);
  const [symbolInput, setSymbolInput] = useState("");
  const [quantityInput, setQuantityInput] = useState("");
  const [amountInput, setAmountInput] = useState("");
  const [noteInput, setNoteInput] = useState("");
  const [editing, setEditing] = useState<PortfolioHoldingRead | null>(null);
  const [kind, setKind] = useState<PortfolioHoldingRead["position_type"]>("cash");
  const [account, setAccount] = useState("unbound");
  const [observedAccount, setObservedAccount] = useState<string | null>(null);
  const loadHadErrorRef = useRef(false);
  const pendingWrites = useRef(new Map<string, string>());
  const awaitingSync = useRef<{ market: string; revision: number | null; message: NonNullable<Message> } | null>(null);
  const awaitingRead = useRef<{ market: string; id: number; revision: number; closed: boolean } | null>(null);

  async function operationFor(payload: string) {
    // Keep only a fingerprint and the operation id across reloads in this tab.
    const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(payload));
    const key = "omi:portfolio:" + Array.from(new Uint8Array(bytes), (v) => v.toString(16).padStart(2, "0")).join("");
    let id = pendingWrites.current.get(key);
    try {
      id ??= sessionStorage.getItem(key) ?? undefined;
      id ??= crypto.randomUUID();
      sessionStorage.setItem(key, id);
    } catch {
      // Storage can be disabled. In that case retain retries for this mounted editor.
      id ??= crypto.randomUUID();
    }
    pendingWrites.current.set(key, id);
    return { id, key };
  }

  function confirmOperation(key: string) {
    pendingWrites.current.delete(key);
    try {
      sessionStorage.removeItem(key);
    } catch {
      // A confirmed write remains successful if tab storage is unavailable.
    }
  }

  const selectedSymbolKey = useMemo(
    () => (selectedSymbol ? normalizeSymbol(selectedSymbol) : null),
    [normalizeSymbol, selectedSymbol]
  );

  const reloadHoldings = useCallback(async () => {
    setLoading(true);
    try {
      const payload = await fetchJson<unknown>("/api/portfolio/holdings/summary", { market });
      const rows = requireJsonArray(isRecord(payload) ? payload.holdings : null, "持股", isPortfolioHolding);
      const latest = isRecord(payload) ? payload.latest_observation : null;
      setObservedAccount(isRecord(latest) && typeof latest.account_ref === "string" ? latest.account_ref : null);
      setHoldings(rows);
      const saved = awaitingRead.current;
      const sync = awaitingSync.current;
      if (sync?.market === market) {
        if (sync.revision == null || (isRecord(payload) && typeof payload.revision === "number" && payload.revision >= sync.revision)) {
          awaitingSync.current = null;
          setMessage(sync.message);
        } else {
          setMessage({ type: "error", text: sync.message.text + " · 清單版本尚未更新，請重載" });
        }
      } else if (saved?.market === market) {
        const current = rows.find((row) => row.id === saved.id);
        if (saved.closed && !current) {
          awaitingRead.current = null;
          setMessage({ type: "success", text: "研究部位已關閉。" });
        } else if (!saved.closed && current && current.revision >= saved.revision) {
          awaitingRead.current = null;
          const conflict = current.reconciliation_status === "conflict";
          setMessage({ type: conflict ? "error" : "success",
            text: `已儲存版本 ${saved.revision}，目前顯示版本 ${current.revision}。${conflict ? "券商回報仍有衝突，請核對。" : ""}` });
        }
      } else if (loadHadErrorRef.current) {
        setMessage((old) => old?.text === "持股讀取失敗，詳情請看更新狀態。" ? null : old);
      }
      if (loadHadErrorRef.current) {
        emitDataStatusEvent({
          market,
          level: "success",
          title: "持股資料已恢復",
          message: "持股清單已重新讀取。",
          source: "portfolio_holdings",
          contextKey: `portfolio:${market}`,
          contextLabel: portfolioMarketLabel(market),
          dedupeKey: `portfolio-load:${market}`,
        });
        loadHadErrorRef.current = false;
      }
      return rows;
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : "持股讀取失敗";
      loadHadErrorRef.current = true;
      emitDataStatusEvent({
        market,
        level: "error",
        title: "持股資料讀取失敗",
        message: errorMessage,
        source: "portfolio_holdings",
        contextKey: `portfolio:${market}`,
        contextLabel: portfolioMarketLabel(market),
        dedupeKey: `portfolio-load:${market}`,
      });
      setMessage({
        type: "error",
        text: awaitingSync.current?.market === market
          ? awaitingSync.current.message.text + " · 清單讀回失敗，請重載"
          : awaitingRead.current?.market === market
          ? (awaitingRead.current.closed ? "已送回關閉結果" : `已儲存版本 ${awaitingRead.current.revision}`) + "，清單尚未確認，請重載。"
          : "持股讀取失敗，詳情請看更新狀態。",
      });
      return null;
    } finally {
      setLoading(false);
    }
  }, [market]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void reloadHoldings();
  }, [reloadHoldings]);

  function edit(row: PortfolioHoldingRead | null) {
    setEditing(row);
    setKind(row?.position_type ?? "cash");
    setAccount(row?.account_ref ?? "unbound");
    setSymbolInput(row?.symbol ?? "");
    setQuantityInput(row ? String(row.quantity) : "");
    setAmountInput(row?.cost_amount == null ? "" : String(row.cost_amount));
    setNoteInput(row?.note ?? "");
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setMessage(null);
    const symbol = normalizeSymbol(symbolInput);
    const quantity = parsePositiveNumber(quantityInput);
    const costAmount = parsePositiveNumber(amountInput);
    if (!symbol || quantity === null || (market === "tw" && !Number.isSafeInteger(quantity)) ||
        (amountInput.trim() && costAmount === null)) {
      setMessage({ type: "error", text: "請確認代號與正數股數。台股須填整數股，總成本未知可留空。" });
      return;
    }
    setLoading(true);
    try {
      const changes = {
        ...(kind === "legacy_unclassified" ? {} : { position_type: kind, side: kind === "short_selling" ? "short" : "long" }),
        quantity: quantityInput.replaceAll(",", "").trim(),
        cost_amount: costAmount === null ? null : amountInput.replaceAll(",", "").trim(),
        note: noteInput.trim() || null,
      };
      const path = "/api/portfolio/holdings";
      const url = editing ? `${path}/${editing.id}` : path;
      const method = editing ? "PATCH" : "POST";
      const payload = editing
        ? { ...changes, expected_revision: editing.revision }
        : { ...changes, market, symbol, currency: defaultCurrency, account_ref: account };
      const operation = await operationFor(JSON.stringify([method, url, payload]));
      const saved = await requestJson<PortfolioHoldingRead>(url, {
        method, body: JSON.stringify({ ...payload, operation_id: operation.id }),
      });
      confirmOperation(operation.key);
      awaitingSync.current = null;
      awaitingRead.current = { market, id: saved.id, revision: saved.revision, closed: false };
      setMessage({ type: "error", text: `已儲存版本 ${saved.revision}，清單尚未確認，請重載。` });
      edit(null);
      await reloadHoldings();
      onSelectSymbol(saved.symbol, saved.symbol_name);
      onChanged?.();
    } catch (error) {
      setMessage({ type: "error", text: error instanceof Error ? error.message : "持倉儲存失敗" });
    } finally {
      setLoading(false);
    }
  }

  async function deleteHolding(holding: PortfolioHoldingRead) {
    if (!window.confirm(`關閉研究部位 ${holding.symbol} ${positionLabels[holding.position_type]}？`)) return;

    setLoading(true);
    setMessage(null);
    try {
      const key = `/api/portfolio/holdings/${holding.id}?expected_revision=${holding.revision}`;
      const operation = await operationFor(key);
      await deleteRequest(`${key}&operation_id=${operation.id}`);
      confirmOperation(operation.key);
      awaitingSync.current = null;
      awaitingRead.current = { market, id: holding.id, revision: holding.revision, closed: true };
      setMessage({ type: "error", text: "已送回關閉結果，請重載確認最新清單。" });
      if (editing?.id === holding.id) edit(null);
      await reloadHoldings();
      onChanged?.();
    } catch (error) {
      setMessage({
        type: "error",
        text: error instanceof Error ? error.message : "刪除持股失敗",
      });
    } finally {
      setLoading(false);
    }
  }

  async function syncKgiHoldings() {
    const marketLabel = market === "tw" ? "台股" : "美股";
    if (market === "us" && !window.confirm(`將同步凱基 API 的${marketLabel}券商部位，保留獨立人工部位，是否繼續？`)) return;

    setSyncing(true);
    setMessage(null);
    try {
      const result = await requestJson<KgiPortfolioSyncRead>("/api/portfolio/holdings/kgi-sync", {
        method: "POST",
        body: JSON.stringify({ market }),
      });
      const detail = market === "tw"
        ? `更新 ${result.updated_count}，關閉 ${result.closed_count}，待核對 ${result.unresolved_count}`
        : `已同步 ${result.holding_count} 檔，成本未知 ${result.missing_cost_basis_count} 檔`;
      const label = { partial: "部分回報，缺列保留", conflict: "持倉有衝突", unavailable: "未取得庫存",
        applied: "已更新", no_change: "無異動", synced: "同步完成" }[result.status];
      const warning = ["partial", "conflict", "unavailable"].includes(result.status);
      const text = [label, detail, ...result.warnings].filter(Boolean).join(" · ");
      awaitingRead.current = null;
      awaitingSync.current = { market, revision: result.revision, message: { type: warning ? "error" : "success", text } };
      const rows = await reloadHoldings();
      emitDataStatusEvent({
        market, level: warning || !rows ? "warning" : "success", title: label, message: text,
        source: result.source, contextKey: `portfolio:${market}`, contextLabel: marketLabel,
        dedupeKey: `portfolio-kgi-sync:${market}`,
      });
      onChanged?.();
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : "凱基持股同步失敗";
      emitDataStatusEvent({
        market,
        level: "error",
        title: "凱基持股同步失敗",
        message: errorMessage,
        source: "kgi_superpy_portfolio",
        contextKey: `portfolio:${market}`,
        contextLabel: marketLabel,
        dedupeKey: `portfolio-kgi-sync:${market}`,
      });
      setMessage({
        type: "error",
        text: errorMessage,
      });
    } finally {
      setSyncing(false);
    }
  }

  return (
    <div className="border-b border-omi-border-subtle pb-2">
      <button
        type="button"
        className="flex w-full items-center gap-1 py-1 pr-3 text-left text-sm text-omi-text-muted hover:bg-omi-surface-muted"
        onClick={() => setExpanded((value) => !value)}
      >
        <span className="h-6 w-4 text-center text-xs text-omi-text-muted">
          {expanded ? "v" : ">"}
        </span>
        <span className="min-w-0 flex-1 truncate font-semibold">持股中</span>
        <span className="text-xs text-omi-text-subtle">{holdings.length}</span>
      </button>

      {expanded ? (
        <div className="space-y-2">
          {!loading && (market === "tw" || market === "us") && <Exposure key={market} market={market} />}
          <div>
            {holdings.map((holding) => {
              const selected = holding.symbol === selectedSymbolKey;
              return (
                <div
                  key={holding.id}
                  className={[
                    "group flex items-center gap-1 py-1.5 pr-2 text-xs",
                    selected
                      ? "omi-sidebar-selected text-omi-text-strong"
                      : "text-omi-text-muted hover:bg-omi-surface-muted",
                  ].join(" ")}
                  style={{ paddingLeft: "24px" }}
                >
                  <button
                    type="button"
                    className="min-w-0 flex-1 text-left"
                    onClick={() => onSelectSymbol(holding.symbol, holding.symbol_name)}
                  >
                    <div className="truncate font-semibold">
                      {holding.symbol} {holding.symbol_name ?? ""}
                    </div>
                    <div className={selected ? "truncate text-omi-text-muted" : "truncate text-omi-text-subtle"}>
                      {positionLabels[holding.position_type]} · {formatNumber(holding.quantity, 8)} 股
                    </div>
                    <div>均價 {holding.average_cost == null ? "未知" : `${holding.currency} ${formatNumber(holding.average_cost, 4)}`}</div>
                    <div title={holding.account_ref}>
                      {holding.account_ref === "unbound" ? "未綁定" : holding.account_ref.slice(-8)}
                      {" · "}{statusLabels[holding.reconciliation_status] ?? holding.reconciliation_status}
                    </div>
                    {holding.evidence?.broker_observation?.quantity_basis === "Inventory.RQTY" && (
                      <div className="break-words">
                        {holding.evidence.broker_observation.source} 今日剩餘股數
                        {holding.evidence.broker_observation.reported_quantity != null &&
                          ` · 彙總 B 原值 ${holding.evidence.broker_observation.reported_quantity}，該欄單位待核對`}
                      </div>
                    )}
                    {holding.reconciliation_status === "conflict" && holding.evidence?.broker_observation && (
                      <div>{holding.evidence.broker_observation.quantity == null
                        ? `券商原值 ${holding.evidence.broker_observation.reported_quantity ?? "未知"}，股數單位待核對`
                        : `券商回報 ${formatNumber(holding.evidence.broker_observation.quantity)} 股，待核對`}</div>
                    )}
                    {holding.source_updated_at && <div>{holding.source === "manual" ? "人工更正" : "觀測時間"} {new Date(holding.source_updated_at).toLocaleString()}</div>}
                  </button>
                  <button type="button" className={buttonClass()} disabled={loading || syncing} onClick={() => edit(holding)}>修改</button>
                  <button type="button" className={buttonClass("danger")} disabled={loading || syncing}
                    onClick={() => void deleteHolding(holding)}>關閉</button>
                </div>
              );
            })}
            {holdings.length === 0 ? (
              <div className="px-6 py-2 text-xs text-omi-text-subtle">尚未加入持股</div>
            ) : null}
          </div>

          <form className="mx-3 space-y-2 border border-omi-border-subtle bg-omi-surface-subtle p-2" onSubmit={handleSubmit}>
            <div className="grid grid-cols-2 gap-2">
              <input
                className={`${inputClass()} col-span-2`}
                disabled={!!editing}
                aria-label="股票代號"
                placeholder={symbolPlaceholder}
                value={symbolInput}
                onChange={(event) => setSymbolInput(event.target.value)}
              />
              <input
                className={inputClass()}
                inputMode="decimal"
                aria-label="數量（股）"
                placeholder="數量（股）"
                value={quantityInput}
                onChange={(event) => setQuantityInput(event.target.value)}
              />
              <input
                className={inputClass()}
                inputMode="decimal"
                aria-label="總成本"
                placeholder={`總成本 ${defaultCurrency}（可留空）`}
                value={amountInput}
                onChange={(event) => setAmountInput(event.target.value)}
              />
            </div>
            {market === "tw" && <>
              <select aria-label="持倉帳戶" className={inputClass()} value={account} disabled={!!editing}
                onChange={(event) => setAccount(event.target.value)}>
                {Array.from(new Set(["unbound", ...holdings.map((h) => h.account_ref), ...(observedAccount ? [observedAccount] : [])]))
                  .map((ref) => <option key={ref} value={ref}>{ref === "unbound" ? "未綁定帳戶" : ref.slice(-8)}</option>)}
              </select>
              <select aria-label="部位類別與方向" className={inputClass()} value={kind}
                onChange={(event) => setKind(event.target.value as PortfolioHoldingRead["position_type"])}>
                {Object.entries(positionLabels).filter(([key]) => key !== "legacy_unclassified" || editing?.position_type === key)
                  .map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </>}
            <input
              className={inputClass()}
              placeholder="備註"
              value={noteInput}
              onChange={(event) => setNoteInput(event.target.value)}
            />
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1">
                <button type="submit" className={buttonClass("primary")} disabled={loading || syncing}>
                  {editing ? "儲存修改" : "+ 持股"}
                </button>
                {editing && <button type="button" className={buttonClass()} onClick={() => edit(null)}>取消</button>}
                {market === "tw" || market === "us" ? (
                  <button type="button" className={buttonClass("ghost")} disabled={loading || syncing} onClick={() => void syncKgiHoldings()}>
                    {syncing ? "同步中" : "同步凱基"}
                  </button>
                ) : null}
              </div>
              <button type="button" className={buttonClass("ghost")} disabled={loading || syncing} onClick={() => void reloadHoldings()}>
                {loading ? "更新中" : "重載"}
              </button>
            </div>
            {message ? (
              <div
                className={[
                  "border px-2 py-1.5 text-xs",
                  message.type === "success"
                    ? "border-omi-market-down-border bg-omi-market-down-soft text-omi-market-down"
                    : "border-omi-danger-border bg-omi-danger-soft text-omi-danger",
                ].join(" ")}
              >
                {message.text}
              </div>
            ) : null}
          </form>
        </div>
      ) : null}
    </div>
  );
}
