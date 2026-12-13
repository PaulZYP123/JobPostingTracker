import { useState, useEffect } from "react";
import { api } from "../services";
import { Expired, type Company } from "../services/types";
export function useSearch(
  query: string,
  mine: Company[],
  expire: (e: Error) => void,
) {
  const [attempt, retry] = useState(0),
    [result, set] = useState<{ items: Company[]; error?: string }>();
  useEffect(() => {
    set(undefined);
    if (!query.trim()) return;
    const ctl = new AbortController();
    const timer = setTimeout(
      () =>
        api
          .search(query.trim(), ctl.signal)
          .then((items) => {
            if (!ctl.signal.aborted) set({ items });
          })
          .catch((e) => {
            if (!ctl.signal.aborted) {
              if (e instanceof Expired) expire(e);
              else set({ items: [], error: e.message });
            }
          }),
      200,
    );
    return () => {
      clearTimeout(timer);
      ctl.abort();
    };
  }, [query, mine, attempt, expire]);
  return { result, retry: () => retry(attempt + 1) };
}
