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

  const refresh = useCallback(async () => {
    try {
      setData(await loadRef.current());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Request failed");
    } finally {
      setLoading(false);
    }
  }, []);

  // Restart from a clean state when the subject (deps) changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => {
    setData(null);
    setLoading(true);
    void refresh();
  }, deps);

  const keepPolling = active(data);
  useEffect(() => {
    if (!keepPolling) return;
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [keepPolling, refresh]);

  return { data, error, loading, refresh };
}
