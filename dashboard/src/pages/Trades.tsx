import { useEffect, useRef } from "react";
import { LineSeries, type UTCTimestamp } from "lightweight-charts";
import { api } from "../api";
import { makeChart, toSec } from "../charts";
import { Badge, Card, Empty, Stat } from "../ui";
import { money, num, pct, price, signed, time, tone, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;

function EquityCurve({ points }: { points: Any[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current || !points.length) return;
    const chart = makeChart(ref.current);
    const s = chart.addSeries(LineSeries, { color: "#4c9aff", lineWidth: 2 });
    let last = 0;
    s.setData(points.map((p) => {
      const t = Math.max(toSec(p.at), last + 1);   // strictly increasing times
      last = t;
      return { time: t as UTCTimestamp, value: num(p.cumulative_pl) ?? 0 };
    }));
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [points]);
  if (!points.length) return <Empty>The curve starts with the first closed trade.</Empty>;
  return <div ref={ref} className="chart" style={{ height: 260 }} />;
}

function StatsTable({ rows }: { rows: Record<string, Any> }) {
  const keys = Object.keys(rows);
  if (!keys.length) return <Empty>No closed trades.</Empty>;
  return (
    <table>
      <thead><tr><th /><th className="num">Trades</th><th className="num">Win rate</th>
        <th className="num">Avg R</th><th className="num">Total R</th>
        <th className="num">Profit factor</th><th className="num">P/L</th></tr></thead>
      <tbody>{keys.map((k) => {
        const s = rows[k];
        return <tr key={k}><td>{k}</td><td className="num">{s.trades}</td>
          <td className="num">{s.win_rate === null ? "–" : pct(s.win_rate * 100, 0)}</td>
          <td className="num">{s.avg_r ?? "–"}</td><td className="num">{s.total_r ?? "–"}</td>
          <td className="num">{s.profit_factor ?? "–"}</td>
          <td className={`num ${tone(s.total_pl)}`}>{signed(s.total_pl)}</td></tr>;
      })}</tbody>
    </table>
  );
}

export default function Trades() {
  const open = usePoll(() => api.get<Any[]>("/trades?status=open"), 5000);
  const closed = usePoll(() => api.get<Any[]>("/trades?status=closed&limit=200"), 30000);
  const perf = usePoll(() => api.get<Any>("/trades/performance"), 30000);
  const o = perf.data?.overall;
  const cur = perf.data?.currencies?.[0] ?? "";
  return (
    <>
      <div className="topbar"><h1>Trades & performance</h1></div>
      <Card title="Active trades" right={<span className="muted">live values from the trade
        monitor (every 15 s)</span>}>
        {!open.data ? <Empty>{open.error ?? "Loading…"}</Empty> : !open.data.length
          ? <Empty>No open trades.</Empty> : (
          <table>
            <thead><tr><th>Broker</th><th>Symbol</th><th>Side</th><th className="num">Lots</th>
              <th className="num">Entry</th><th className="num">Current</th>
              <th className="num">Stop</th><th className="num">Target</th>
              <th className="num">P/L</th><th className="num">Risk</th><th>Open for</th>
              <th>Status</th></tr></thead>
            <tbody>{open.data.map((t: Any) => (
              <tr key={t.id}><td>{t.broker}</td><td>{t.symbol}</td>
                <td className={t.direction === "BUY" ? "pos" : "neg"}>{t.direction}</td>
                <td className="num">{t.volume}</td><td className="num">{price(t.entry)}</td>
                <td className="num">{price(t.current_price)}</td>
                <td className="num">{price(t.stop_loss)}{t.break_even_done && " (BE)"}</td>
                <td className="num">{price(t.take_profit)}</td>
                <td className={`num ${tone(t.floating_pl)}`}>{signed(t.floating_pl)}</td>
                <td className="num">{money(t.planned_risk)} ({pct(t.planned_risk_pct)})</td>
                <td>{t.duration_min === null ? "–" : t.duration_min < 120
                  ? `${t.duration_min} min` : `${(t.duration_min / 60).toFixed(1)} h`}</td>
                <td>{t.status === "open" && t.stop_verified
                  ? <Badge kind="ok">stop verified</Badge>
                  : <Badge kind={t.status === "unprotected" ? "bad" : "warn"}>{t.status}</Badge>}</td>
              </tr>))}</tbody>
          </table>)}
      </Card>

      <div className="grid g4 section">
        <Stat label="Closed trades" value={o?.trades ?? "–"}
          sub={o ? `${o.wins} won · ${o.losses} lost` : undefined} />
        <Stat label="Win rate" value={o?.win_rate === null || !o ? "–" : pct(o.win_rate * 100, 0)} />
        <Stat label="Average R" value={o?.avg_r ?? "–"} sub={`total ${o?.total_r ?? "–"} R`} />
        <Stat label="Profit factor" value={o?.profit_factor ?? "–"} />
        <Stat label="Total P/L" value={signed(o?.total_pl)} cls={tone(o?.total_pl)}
          sub={cur} />
      </div>

      <div className="grid g2 section">
        <Card title="Cumulative P/L"><EquityCurve points={perf.data?.equity_curve ?? []} /></Card>
        <div className="grid">
          <Card title="By instrument"><StatsTable rows={perf.data?.by_instrument ?? {}} /></Card>
          <Card title="By broker"><StatsTable rows={perf.data?.by_broker ?? {}} /></Card>
        </div>
      </div>

      <div className="section">
        <Card title="Trade history">
          {!closed.data?.length ? <Empty>No closed trades yet.</Empty> : (
            <table>
              <thead><tr><th>Closed</th><th>Broker</th><th>Symbol</th><th>Side</th>
                <th className="num">Lots</th><th className="num">Entry</th>
                <th className="num">Exit</th><th>Reason</th><th className="num">P/L</th>
                <th className="num">R</th><th>Held</th></tr></thead>
              <tbody>{closed.data.map((t: Any) => (
                <tr key={t.id}><td>{time(t.closed_at, true)}</td><td>{t.broker}</td>
                  <td>{t.symbol}</td>
                  <td className={t.direction === "BUY" ? "pos" : "neg"}>{t.direction}</td>
                  <td className="num">{t.volume}</td><td className="num">{price(t.entry)}</td>
                  <td className="num">{price(t.close_price)}</td><td>{t.close_reason}</td>
                  <td className={`num ${tone(t.realized_pl)}`}>{signed(t.realized_pl)}</td>
                  <td className={`num ${tone(t.r_multiple)}`}>{t.r_multiple ?? "–"}</td>
                  <td>{t.duration_min === null ? "–" : `${t.duration_min} min`}</td></tr>))}
              </tbody>
            </table>)}
        </Card>
      </div>
    </>
  );
}
