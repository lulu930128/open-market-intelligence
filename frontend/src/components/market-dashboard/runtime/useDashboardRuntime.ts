"use client";

import { refreshMarketCalendarStatus } from "@/lib/marketCalendarStatus";
import { useEffect } from "react";

function useMarketCalendarPolling() {
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;

    async function loadCalendarStatus() {
      try {
        await refreshMarketCalendarStatus("all");
      } catch (error) {
        console.warn("Market calendar status refresh failed.", error);
      } finally {
        if (!cancelled) {
          timer = window.setTimeout(loadCalendarStatus, 60_000);
        }
      }
    }

    void loadCalendarStatus();

    return () => {
      cancelled = true;
      if (timer !== undefined) {
        window.clearTimeout(timer);
      }
    };
  }, []);
}

export function useDashboardRuntime() {
  useMarketCalendarPolling();
}
