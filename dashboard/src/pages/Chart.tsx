import { useEffect, useRef, useState } from "react";
import { CandlestickSeries, LineSeries, LineStyle, type UTCTimestamp } from "lightweight-charts";
import { api } from "../api";
import { ema, makeChart, toSec } from "../charts";
import { Badge, Bias, Card, Empty } from "../ui";
import { num, price, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const TFS = ["D1", "H4", "H1", "M15", "M5"];
const INSTRUMENTS = ["XAUUSD", "US30", "NAS100"];

export default function Chart() {
  const accounts = usePoll(() => api.get<Any[]>("/accounts"), 60000);
  const [acc, setAcc] = useState<number | null>(null);
  const [inst, setInst] = useState("XAUUSD");
  const [tf, setTf] = useState("H1");
  const [showZones, setShowZones] = useState(true);
  const ref = useRef<HTMLDivElement>(null);

  const active = (accounts.data ?? []).filter((a: Any) => a.connection_status !== "unknown");
  useEffect(() => {
    if (acc === null && active.length) setAcc(active[0].id);
  }, [acc, active]);

  const candles = usePoll(() => acc === null ? Promise.resolve(null)
    : api.get<Any>(`/market/${acc}/${inst}/candles?timeframe=${tf}&limit=400`), 30000,
  [acc, inst, tf]);
  const analysis = usePoll(() => acc === null ? Promise.resolve(null)
    : api.get<Any>(`/market/${acc}/${inst}/analysis`), 60000, [acc, inst]);
  const a = analysis.data?.timeframes?.[tf];

  useEffect(() => {
    const bars = candles.data?.bars;
    if (!ref.current || !bars?.length) return;
    const chart = makeChart(ref.current);
    const s = chart.addSeries(CandlestickSeries, { upColor: "#3fb950", downColor: "#f85149",
      borderVisible: false, wickUpColor: "#3fb950", wickDownColor: "#f85149" });
    const data = bars.map((b: Any) => ({ time: toSec(b.time) as UTCTimestamp,
      open: b.open, high: b.high, low: b.low, close: b.close }));
    s.setData(data);
    const closes = bars.map((b: Any) => b.close as number);
    for (const [n, color] of [[20, "#d29922"], [50, "#a371f7"], [200, "#4c9aff"]] as const) {
      const line = chart.addSeries(LineSeries, { color, lineWidth: 1, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false, title: `EMA ${n}` });
      line.setData(ema(closes, n).flatMap((v, i) => v === null ? []
        : [{ time: data[i].time, value: v }]));
    }
    if (showZones && a?.zones) {
      for (const z of a.zones as Any[]) {
        const ref_ = z.source !== "swing";
        const color = z.zone_type === "support" ? "#3fb950" : "#f85149";
        const lo = num(z.price_low)!, hi = num(z.price_high)!;
        const label = ref_ ? z.source.replace(/_/g, " ") : `${z.zone_type} ×${z.strength}`;
        s.createPriceLine({ price: (lo + hi) / 2, color, lineWidth: ref_ ? 1 : 2,
          lineStyle: ref_ ? LineStyle.Dotted : LineStyle.Dashed, axisLabelVisible: false,
          title: label });
      }
    }
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [candles.data, a, showZones]);

  return (
    <>
      <div className="topbar">
        <h1>Chart</h1>
        <select value={acc ?? ""} onChange={(e) => setAcc(Number(e.target.value))}>
          {active.map((x: Any) => <option key={x.id} value={x.id}>{x.broker} {x.login}</option>)}
        </select>
        <select value={inst} onChange={(e) => setInst(e.target.value)}>
          {INSTRUMENTS.map((i) => <option key={i}>{i}</option>)}</select>
        <div className="row">{TFS.map((t) => <button key={t}
          className={`btn sm ${t === tf ? "primary" : ""}`} onClick={() => setTf(t)}>{t}</button>)}
        </div>
        <label className="row"><input type="checkbox" checked={showZones}
          onChange={(e) => setShowZones(e.target.checked)} /> zones & levels</label>
      </div>
      <Card title={`${candles.data?.symbol ?? inst} · ${tf}`} right={a && <span className="row">
        <span>bias <Bias v={a.bias} /></span><span className="muted">structure {a.structure}</span>
        {(a.patterns ?? []).map((p: string) => <Badge key={p}>{p.replace(/_/g, " ")}</Badge>)}
      </span>}>
        {!candles.data?.bars?.length ? <Empty>{candles.error ?? "Loading…"}</Empty>
          : <div ref={ref} className="chart" />}
        <div className="row muted" style={{ marginTop: 8, fontSize: 12 }}>
          <span style={{ color: "#d29922" }}>EMA 20</span>
          <span style={{ color: "#a371f7" }}>EMA 50</span>
          <span style={{ color: "#4c9aff" }}>EMA 200</span>
          <span>dashed: swing zones (×touches) · dotted: previous day/week and session levels</span>
        </div>
      </Card>
      {a && (
        <div className="grid g2 section">
          <Card title="Indicators (last completed bar)">
            <dl className="kv">{Object.entries(a.indicators ?? {}).flatMap(([k, v]) => [
              <dt key={`k${k}`}>{k}</dt>, <dd key={`v${k}`}>{price(v as Any)}</dd>])}</dl>
          </Card>
          <Card title="Structure">
            <dl className="kv">
              <dt>Trend</dt><dd><Bias v={a.trend} /></dd>
              <dt>Last BOS</dt><dd>{a.last_bos ? `${a.last_bos.direction} through ${price(
                a.last_bos.level)}` : "–"}</dd>
              <dt>Last CHoCH</dt><dd>{a.last_choch ? `${a.last_choch.direction} through ${price(
                a.last_choch.level)}` : "–"}</dd>
              <dt>Notes</dt><dd>{(a.notes ?? []).join("; ") || "–"}</dd>
            </dl>
          </Card>
        </div>)}
    </>
  );
}
