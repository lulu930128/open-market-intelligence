"use client";

import { useEffect, useRef, useState } from "react";
import { useI18n, useT } from "@/i18n";
import { requestJson } from "@/lib/api";

type Mode = "upcoming" | "events" | "releases";
type Country = "TW" | "US";
type Evidence = {
  id: string;
  title?: string;
  release_group?: string;
  reference_period?: string;
  scheduled_at?: string;
  scheduled_date?: string;
  last_updated_at?: string;
  status?: string;
  verification_status?: string;
  release_url?: string;
  representative_url?: string;
  calendar_versions?: { source_url?: string }[];
  observations?: { id: string; indicator_id: string; actual: number | null; unit: string }[];
};
type Slot = {
  status: string;
  time_basis?: string;
  items: Evidence[];
  freshness?: { status?: string };
  coverage?: { status?: string };
  missing?: string[];
  warnings?: (string | { code?: string; message?: string })[];
  pagination?: { next_cursor?: string | null };
};
type Query = { cap: "macro.official_releases" | "events.window"; params: Record<string,string> };
type Envelope = { contract_version: string; evidence?: { data?: Record<string,Slot> } };

function publicLink(value?: string) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : undefined;
  } catch { return undefined; }
}

export default function AtlasMarketEvidence({ country }: { country: Country }) {
  const t = useT();
  const { locale } = useI18n();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<Mode>("upcoming");
  const [end, setEnd] = useState("");
  const [query, setQuery] = useState<Query>();
  const [slot, setSlot] = useState<Slot>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  function clear() {
    active.current?.abort();
    active.current = null;
    setQuery(undefined);
    setSlot(undefined);
    setError("");
    setBusy(false);
  }

  async function read(next: Query, cursor?: string) {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setQuery(next);
    setBusy(true);
    setError("");
    if (!cursor) setSlot(undefined);
    try {
      const response = await requestJson<Envelope>("/api/ai/ask", {
        method: "POST", signal: controller.signal,
        body: JSON.stringify({
          question: next.cap, target: { type: "market", market: country, id: country },
          selection: { include: [next.cap], parameters: { [next.cap]: { ...next.params, ...(cursor ? { cursor } : {}) } } },
          mode: "data_only", allow_llm: false, allow_write: false, realtime_policy: "cache_only", refresh_policy: { mode: "off" }
        })
      });
      if (controller.signal.aborted) return;
      const result = response.evidence?.data?.[next.cap];
      if (response.contract_version !== "omi.decision.v4" || !result || !Array.isArray(result.items)) {
        throw new Error(t("atlasMarket.unavailable"));
      }
      setSlot(previous => cursor && previous ? { ...result, items: [...previous.items, ...result.items] } : result);
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : t("atlasMarket.unavailable"));
    } finally {
      if (active.current === controller) setBusy(false);
    }
  }

  function search() {
    if (mode === "upcoming") {
      void read({ cap: "macro.official_releases", params: { country, from: new Date().toISOString() } });
    } else {
      const until = end ? new Date(end) : new Date();
      if (Number.isNaN(until.getTime())) { setError(t("atlasMarket.invalidTime")); return; }
      const window = { country, from: new Date(until.getTime() - 10 * 60_000).toISOString(), to: until.toISOString() };
      void read(mode === "events" ? { cap: "events.window", params: { ...window, domain: "finance" } }
        : { cap: "macro.official_releases", params: window });
    }
  }

  return <section className="my-2 border-y border-omi-border-subtle bg-omi-surface text-sm" data-atlas-market={country}>
    <button type="button" aria-expanded={open} className="w-full py-2 text-left font-bold" onClick={() => { if (open) clear(); setOpen(!open); }}>
      {t("atlasMarket.title")} <span aria-hidden="true">{open ? "▴" : "▾"}</span>
    </button>
    {open && <div className="space-y-2 pb-3">
      <form className="flex flex-wrap items-center gap-2" onSubmit={event => { event.preventDefault(); search(); }}>
        <select aria-label={t("atlasMarket.title")} className="border border-omi-border bg-omi-surface px-2 py-1" value={mode}
          onChange={event => { clear(); setMode(event.target.value as Mode); }}>
          <option value="upcoming">{t("atlasMarket.upcoming")}</option>
          <option value="events">{t("atlasMarket.events")}</option>
          <option value="releases">{t("atlasMarket.releases")}</option>
        </select>
        {mode !== "upcoming" && <label className="flex flex-wrap items-center gap-2">{t("atlasMarket.end")}
          <input type="datetime-local" className="border border-omi-border bg-omi-surface px-1" value={end}
            onChange={event => { clear(); setEnd(event.target.value); }} /></label>}
        <button className="border border-omi-control px-3 py-1" disabled={busy}>{t("atlasMarket.read")}</button>
      </form>
      <div aria-live="polite">
        {busy && <p>{t("atlasMarket.loading")}</p>}
        {error && <p role="alert">{error}</p>}
        {slot && <>
          <p className="text-xs text-omi-text-muted">Open Intel Atlas · {slot.status} · {t("atlasMarket.freshness")} {slot.freshness?.status || "unknown"} · {t("atlasMarket.coverage")} {slot.coverage?.status || "unknown"}</p>
          {slot.time_basis === "event_last_updated_at_no_causal_attribution" && <p className="text-xs text-omi-text-muted">{t("atlasMarket.eventTimeBasis")}</p>}
          {slot.missing?.length ? <p>{slot.missing.join(" · ")}</p> : null}
          {slot.warnings?.length ? <details className="text-xs text-omi-text-muted"><summary className="cursor-pointer">{t("atlasMarket.warnings")} ({slot.warnings.length})</summary>
            <ul className="break-words">{slot.warnings.map((w, index) => <li key={index}>{typeof w === "string" ? w : w.message || w.code}</li>)}</ul></details> : null}
          {slot.status === "ready_empty" && <p>{t("atlasMarket.empty")}</p>}
          <ul className="divide-y divide-omi-border-subtle">{slot.items.map(item => {
            const time = item.scheduled_at || item.last_updated_at;
            const link = publicLink(item.release_url || item.representative_url || item.calendar_versions?.[0]?.source_url);
            return <li key={item.id} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 py-2">
              <time className="font-mono text-xs">{time ? new Date(time).toLocaleString(locale) : item.scheduled_date}</time>
              <strong className="min-w-0 break-words">{item.title || [item.release_group?.toUpperCase(), item.reference_period].filter(Boolean).join(" · ")}</strong>
              <span>{item.status || item.verification_status}</span>
              {link && <a className="underline" href={link} target="_blank" rel="noreferrer">{t("atlasMarket.source")}</a>}
              {item.release_group && !query?.params.release_id && <button className="underline" type="button" disabled={busy}
                onClick={() => void read({ cap: "macro.official_releases", params: { release_id: item.id } })}>{t("atlasMarket.detail")}</button>}
              {item.observations?.length ? <ul className="w-full text-xs">{item.observations.map(o =>
                <li key={o.id}>{o.indicator_id} · {o.actual ?? "—"} {o.unit}</li>)}</ul> : null}
            </li>;
          })}</ul>
          {slot.pagination?.next_cursor && query && <button type="button" disabled={busy} className="underline"
            onClick={() => void read(query, slot.pagination?.next_cursor || undefined)}>{t("atlasMarket.more")}</button>}
        </>}
      </div>
    </div>}
  </section>;
}
