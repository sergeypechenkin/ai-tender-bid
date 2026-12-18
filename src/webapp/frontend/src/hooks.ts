import { useCallback, useEffect, useRef, useState } from "react";

export const POLL_MS = 3000;

export interface Polled<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  refresh(): Promise<void>;
}

/** Loads once, then repeats every few seconds while `active(data)` is true. */
export function usePolling<T>(
  load: () => Promise<T>,
  active: (data: T | null) => boolean,
  deps: unknown[],
): Polled<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const loadRef = useRef(load);
  loadRef.current = load;

  const generation = useRef(0);
  const requestId = useRef(0);
  const settledId = useRef(0);
  const refresh = useCallback(async () => {
    const subject = generation.current;
    const id = ++requestId.current;
    const isCurrent = () => subject === generation.current && id >= settledId.current;
    try {
      const next = await loadRef.current();
      if (isCurrent()) {
        settledId.current = id;
        setData(next);
        setError(null);
      }
    } catch (e) {
      if (isCurrent()) {
        settledId.current = id;
        setError(e instanceof Error ? e.message : "Request failed");
      }
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, []);

  // Restart from a clean state when the subject (deps) changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => {
    setData(null);
    setError(null);
    setLoading(true);
    void refresh();
    return () => { generation.current++; };
  }, deps);

  const keepPolling = error !== null || active(data);
  useEffect(() => {
    if (!keepPolling) return;
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [keepPolling, refresh]);

  return { data, error, loading, refresh };
}

/**
 * The current time, re-read every second while `enabled`. It only drives the live elapsed timers
 * (computed from recorded start times in the browser); it never causes a request.
 */
export function useNow(enabled: boolean, intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!enabled) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [enabled, intervalMs]);
  return now;
}
