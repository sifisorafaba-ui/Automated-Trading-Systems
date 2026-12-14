import { ColorType, createChart, type IChartApi } from "lightweight-charts";

export function makeChart(el: HTMLElement): IChartApi {
  return createChart(el, {
    autoSize: true,
    layout: { background: { type: ColorType.Solid, color: "#161c24" }, textColor: "#8b98a8",
      fontFamily: "Segoe UI, system-ui, sans-serif" },
    grid: { vertLines: { color: "#1f2833" }, horzLines: { color: "#1f2833" } },
    rightPriceScale: { borderColor: "#273140" },
    timeScale: { borderColor: "#273140", timeVisible: true, secondsVisible: false },
    crosshair: { mode: 0 },
  });
}

export const toSec = (iso: string) => Math.floor(new Date(iso).getTime() / 1000);

/** Exponential moving average seeded with the simple average of the first n values. */
export function ema(values: number[], n: number): (number | null)[] {
  const out: (number | null)[] = values.map(() => null);
  if (values.length < n) return out;
  let prev = values.slice(0, n).reduce((a, b) => a + b, 0) / n;
  out[n - 1] = prev;
  const k = 2 / (n + 1);
  for (let i = n; i < values.length; i++) {
    prev = prev + k * (values[i] - prev);
    out[i] = prev;
  }
  return out;
}
