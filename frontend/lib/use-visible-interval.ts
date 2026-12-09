"use client";

import { useEffect, useRef } from "react";

export interface VisibleIntervalOptions {
  /** Fire callback once immediately when the effect starts (default: true). */
  immediate?: boolean;
  /** Refresh immediately when the tab becomes visible again (default: true). */
  refreshOnVisible?: boolean;
}

/**
 * Visibility-aware polling hook (FE-02 / DB-02).
 *
 * Skips interval ticks while `document.visibilityState === "hidden"` so background
 * browser tabs do not hammer backend endpoints and PostgreSQL, and optionally
 * triggers one refresh when the user returns to the tab.
 */
export function useVisibleInterval(
  callback: () => void,
  delayMs: number | null,
  options: VisibleIntervalOptions = {},
): void {
  const { immediate = true, refreshOnVisible = true } = options;
  const savedCallback = useRef(callback);
  const lastRunRef = useRef<number>(0);

  useEffect(() => {
    savedCallback.current = callback;
  }, [callback]);

  useEffect(() => {
    if (delayMs === null || delayMs <= 0) return;

    const invoke = () => {
      lastRunRef.current = Date.now();
      savedCallback.current();
    };

    if (immediate) {
      invoke();
    } else {
      lastRunRef.current = Date.now();
    }

    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        return;
      }
      invoke();
    }, delayMs);

    const onVisibilityChange = () => {
      if (!refreshOnVisible) return;
      if (typeof document === "undefined" || document.visibilityState !== "visible") {
        return;
      }
      if (Date.now() - lastRunRef.current >= delayMs) {
        invoke();
      }
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }

    return () => {
      window.clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, [delayMs, immediate, refreshOnVisible]);
}
