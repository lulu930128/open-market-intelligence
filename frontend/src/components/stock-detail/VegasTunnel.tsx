"use client";

import { useEffect, useState } from "react";
import { fetchJson } from "@/lib/api";

export type VegasPoint = {
  day: string;
  ema144: number;
  ema169: number;
  ema576: number | null;
  ema676: number | null;
  signal: "pullback" | "breakout" | null;
  retest: boolean;
  weight: number | null;
  distance_pct: number | null;
};
type Series = { symbol: string; basis: string; sessions: number; points: VegasPoint[] };
const preference = "omi.tw.daily.vegas";

export function useVegasTunnel(symbol: string | null, lastDay?: string) {
  const [enabled, setEnabled] = useState(() => {
    try { return localStorage.getItem(preference) !== "off"; }
    catch { return true; }
  });
  const [result, setResult] = useState<{ key: string; data?: Series }>();
  const key = JSON.stringify([symbol, lastDay]);
  useEffect(() => {
    if (!enabled || !symbol || !lastDay) return;
    const controller = new AbortController();
    fetchJson<Series>(`/api/market/bars/${encodeURIComponent(symbol)}/vegas`, {}, { signal: controller.signal })
      .then(data => {
        if (data.symbol !== symbol || !Array.isArray(data.points)) throw new Error("Vegas series mismatch");
        if (!controller.signal.aborted) setResult({ key, data });
      })
      .catch(() => { if (!controller.signal.aborted) setResult({ key }); });
    return () => controller.abort();
  }, [enabled, symbol, lastDay, key]);
  const current = result?.key === key ? result : undefined;
  const data = current?.data;
  const control = symbol && <label className="flex items-center gap-2 px-3 py-2 text-xs text-omi-text-muted">
    <input type="checkbox" checked={enabled} onChange={event => {
      setEnabled(event.target.checked);
      try { localStorage.setItem(preference, event.target.checked ? "on" : "off"); }
      catch { /* Session-only preference. */ }
    }} />
    Vegas Tunnel
    {enabled && (data ? <>
      <span style={{ color: "#0ba99b" }}>144／169</span>
      <span style={{ color: "#9784db" }}>576／676</span>
      {data.basis} · {data.sessions < 169 ? "短帶資料不足" : data.sessions < 676 ? "長帶資料不足" : "雙通道"}
      （{data.sessions} 根完成日 K）
    </> : current ? "讀取失敗" : "讀取中…")}
  </label>;
  return { control, points: enabled && symbol ? data?.points : undefined };
}

type Coordinate = { x: number; y: number };
export function VegasOverlay({ points, project }: {
  points?: VegasPoint[];
  project: (day: string, price: number) => Coordinate | null;
}) {
  if (!points?.length) return null;
  function band(fast: "ema144" | "ema576", slow: "ema169" | "ema676", color: string) {
    const first: string[] = [];
    const second: string[] = [];
    for (const point of points ?? []) {
      const a = point[fast], b = point[slow];
      if (a === null || b === null) continue;
      const top = project(point.day, a), bottom = project(point.day, b);
      if (!top || !bottom) continue;
      first.push(`${top.x},${top.y}`);
      second.push(`${bottom.x},${bottom.y}`);
    }
    if (!first.length) return null;
    return <g stroke={color} strokeWidth={1.4} fill="none">
      <polygon stroke="none" fill={color} fillOpacity={0.18} points={[...first, ...second.slice().reverse()].join(" ")} />
      <polyline points={first.join(" ")} /><polyline points={second.join(" ")} />
    </g>;
  }
  return <g pointerEvents="none" data-testid="vegas-tunnel">
    {band("ema576", "ema676", "#9784db")}
    {band("ema144", "ema169", "#0ba99b")}
    {points.map(point => {
      if (!point.signal) return null;
      const pos = project(point.day, Math.min(point.ema144, point.ema169));
      if (!pos) return null;
      return <text key={point.day} x={pos.x} y={pos.y + 14} fontSize={11} textAnchor="middle"
        stroke="var(--omi-surface)" strokeWidth={3} paintOrder="stroke" fill="#0ba99b">
        {point.signal === "breakout" ? "突破" : point.retest ? "突破後回踩" : "回踩"}
      </text>;
    })}
  </g>;
}
