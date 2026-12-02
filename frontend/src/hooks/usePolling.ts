import { useEffect, useRef, useState, useCallback } from 'react';

type FetchFunction<T> = () => Promise<T>;

export function usePolling<T>(
  fetchFn: FetchFunction<T>,
  intervalMs: number = 30000,
  startImmediately: boolean = true
) {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState<boolean>(startImmediately);
  const [error, setError] = useState<Error | null>(null);

  const fetchFnRef = useRef(fetchFn);
  useEffect(() => {
    fetchFnRef.current = fetchFn;
  }, [fetchFn]);

  const dataRef = useRef(data);
  useEffect(() => {
    dataRef.current = data;
  }, [data]);

  const isFetchingRef = useRef(false);
  const mountedRef = useRef(false);
  const timerRef = useRef<number | null>(null);

  const execute = useCallback(async () => {
    if (!mountedRef.current || isFetchingRef.current) return;

    isFetchingRef.current = true;
    try {
      if (dataRef.current === null) {
        setLoading(true);
      }
      const result = await fetchFnRef.current();
      if (mountedRef.current) {
        setData(result);
        setError(null);
      }
    } catch (err: unknown) {
      if (mountedRef.current) {
        setError(err instanceof Error ? err : new Error(String(err)));
      }
    } finally {
      isFetchingRef.current = false;
      if (mountedRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;

    let initialTimer: number | null = null;
    if (startImmediately) {
      initialTimer = window.setTimeout(() => {
        void execute();
      }, 0);
    }

    timerRef.current = window.setInterval(() => {
      void execute();
    }, intervalMs);

    return () => {
      mountedRef.current = false;
      if (initialTimer !== null) {
        window.clearTimeout(initialTimer);
      }
      if (timerRef.current !== null) {
        window.clearInterval(timerRef.current);
      }
    };
  }, [execute, intervalMs, startImmediately]);

  return { data, loading, error, refetch: execute };
}
