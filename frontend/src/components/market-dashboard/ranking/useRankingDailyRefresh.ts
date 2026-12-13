"use client";

import { isJobTerminal, pollJobUntilComplete, requestBackfillJob } from "@/lib/jobs";
import type { JobRunRead } from "@/types/market";
import { useEffect, useRef, useState } from "react";

type RefreshState = {
  pending: boolean;
  job?: JobRunRead;
};

// A stale ranking is a read result. Only the explicit action may submit a job.
// If polling is interrupted after admission, reconnect to that same JobRun.
export function useRankingDailyRefresh(
  groupId: number | null,
  path: (id: number) => string,
  reload: (id: number) => void | Promise<unknown>,
  onError: (error: unknown, id: number) => void
) {
  const [states, setStates] = useState<Record<number, RefreshState>>({});
  const active = useRef(new Map<number, AbortController>());
  const selected = useRef(groupId);
  useEffect(() => {
    selected.current = groupId;
  }, [groupId]);
  useEffect(() => {
    const controllers = active.current;
    return () => {
      for (const controller of controllers.values()) controller.abort();
      controllers.clear();
    };
  }, []);

  const state = groupId === null ? undefined : states[groupId];
  async function refreshDailyPrices() {
    if (groupId === null || active.current.has(groupId)) return;
    const id = groupId;
    const controller = new AbortController();
    const { signal } = controller;
    active.current.set(id, controller);
    let job = state?.job;
    if (job && isJobTerminal(job)) job = undefined;
    function publish(pending: boolean) {
      if (signal.aborted) return;
      const next = { pending, job };
      setStates((previous) => ({ ...previous, [id]: next }));
    }
    const options = {
      timeoutMs: null,
      signal,
      onUpdate(value: JobRunRead) {
        job = value;
        publish(true);
      },
    };
    publish(true);
    try {
      if (job) {
        await pollJobUntilComplete(job.id, options);
      } else {
        await requestBackfillJob(path(id), { method: "POST" }, undefined, options);
      }
      if (!signal.aborted && selected.current === id) await reload(id);
    } catch (error) {
      if (!signal.aborted) onError(error, id);
    } finally {
      if (active.current.get(id) === controller) active.current.delete(id);
      publish(false);
    }
  }

  return { refreshDailyPrices, dailyRefresh: state };
}
