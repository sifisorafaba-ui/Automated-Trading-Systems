import { useCallback, useEffect, useRef, useState } from "react";

type Num = number | string | null | undefined;

export function num(v: Num): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

export function money(v: Num, currency = "", digits = 2): string {
  const n = num(v);
  if (n === null) return "–";
  const s = n.toLocaleString(undefined, { minimumFractionDigits: digits,
    maximumFractionDigits: digits });
  return currency ? `${currency} ${s}` : s;
}

export function signed(v: Num, digits = 2): string {
  const n = num(v);
  if (n === null) return "–";
  return (n > 0 ? "+" : "") + n.toLocaleString(undefined, { minimumFractionDigits: digits,
    maximumFractionDigits: digits });
}

export function pct(v: Num, digits = 2): string {
  const n = num(v);
  return n === null ? "–" : `${n.toFixed(digits)}%`;
}

export function price(v: Num): string {
  const n = num(v);
  if (n === null) return "–";
  return n.toLocaleString(undefined, { maximumFractionDigits: 5 });
}

export function time(iso: string | null | undefined, withDate = false): string {
  if (!iso) return "–";
  const d = new Date(iso);
  return withDate
    ? d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit",
        minute: "2-digit" })
    : d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function ago(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "never";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

export function tone(v: Num): "pos" | "neg" | "" {
  const n = num(v);
  return n === null || n === 0 ? "" : n > 0 ? "pos" : "neg";
}

/** Fetch now and then every `ms`; keeps the last good value if a refresh fails. */
export function usePoll<T>(load: () => Promise<T>, ms: number, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loadRef = useRef(load);
  loadRef.current = load;
  const refresh = useCallback(async () => {
    try {
      setData(await loadRef.current());
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);
  useEffect(() => {
    refresh();
    const id = setInterval(refresh, ms);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ms, refresh, ...deps]);
  return { data, error, refresh };
}
