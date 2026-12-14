import { api } from "../api";
import { Badge, Bias, Card, Empty, Stat } from "../ui";
import { ago, money, pct, price, signed, time, tone, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;

export function Banners({ o }: { o: Any }) {
  const out = [];
  if (o.controls.emergency_stop) out.push(<div key="es" className="banner bad">
    Emergency stop is active{o.controls.close_all_requested ? " — closing all positions" : ""}.
    No new trades.</div>);
  else if (!o.controls.auto_trading) out.push(<div key="at" className="banner warn">
    Automated trading is off. Signals are recorded but not traded.</div>);
  if (o.limits && !o.limits.approved) out.push(<div key="lim" className="banner warn">
    Risk limits v{o.limits.version} are not approved.</div>);
  if (o.lockout.locked) out.push(<div key="lo" className="banner bad">
    Locked out after {o.lockout.streak} consecutive losses today.</div>);
  for (const a of o.accounts) {
    if (a.connection === "connected" && (a.heartbeat_age_s ?? 999) >= 90) out.push(<div key={`h${a.id}`} className="banner bad">
      {a.broker} worker has not reported for {Math.round((a.heartbeat_age_s ?? 0) / 60)} min: is it running?</div>);
    else if (a.connection !== "connected") out.push(<div key={`c${a.id}`} className="banner bad">
      {a.broker} is {a.connection}{a.last_error ? `: ${a.last_error}` : ""}</div>);
  }
  return <>{out}</>;
}

export default function Overview() {
  const ov = usePoll(() => api.get<Any>("/dashboard/overview"), 5000);
  const mk = usePoll(() => api.get<Any>("/dashboard/market"), 15000);
  const nw = usePoll(() => api.get<Any[]>("/news/upcoming?hours=72&impact=high"), 60000);
  const o = ov.data;
  if (!o) return <div className="muted">{ov.error ?? "Loading…"}</div>;
  const p = o.portfolio;
  const cur = (p.currencies ?? [])[0] ?? "";
  return (
    <>
      <div className="topbar">
        <h1>Overview</h1>
        <Badge kind={o.controls.auto_trading && !o.controls.emergency_stop ? "ok" : "warn"}>
          Auto-trading {o.controls.auto_trading && !o.controls.emergency_stop ? "on" : "off"}
        </Badge>
        <Badge kind="info">{o.controls.mode}</Badge>
        {o.sessions.length ? o.sessions.map((s: string) => <Badge key={s}>{s}</Badge>)
          : <Badge>no session open</Badge>}
        {ov.error && <span className="error">refresh failed: {ov.error}</span>}
      </div>
      <Banners o={o} />

      <div className="grid g4">
        <Stat label="Portfolio equity" value={money(p.equity, cur)}
          sub={`${o.accounts.length} accounts`} />
        <Stat label="Today's P/L" value={signed(p.daily_pl)} cls={tone(p.daily_pl)}
          sub={`daily loss ${pct(p.daily_loss_pct)} of max ${pct(o.limits?.max_daily_loss_pct, 1)}`} />
        <Stat label="Open risk" value={pct(p.open_risk_pct)}
          sub={`${money(p.open_risk)} · max ${pct(o.limits?.max_combined_open_risk_pct, 1)}`} />
        <Stat label="Drawdown" value={pct(p.drawdown_pct)}
          sub={`max ${pct(o.limits?.max_drawdown_pct, 1)}`} />
        <Stat label="Open positions" value={p.open_positions ?? 0}
          sub={`risk per trade ${pct(o.limits?.risk_per_trade_pct, 1)}`} />
      </div>

      <div className="grid g2 section">
        {o.accounts.map((a: Any) => (
          <Card key={a.id} title={`${a.broker_name} · ${a.login}`} right={<span className="row">
            <Badge kind={a.mode === "demo" ? "info" : "bad"}>{a.mode}</Badge>
            <Badge kind={a.connection === "connected" && (a.heartbeat_age_s ?? 999) < 90 ? "ok" : "bad"}>{a.connection === "connected" && (a.heartbeat_age_s ?? 999) >= 90 ? "no heartbeat" : a.connection}</Badge>
          </span>}>
            <dl className="kv">
              <dt>Balance</dt><dd>{money(a.balance, a.currency)}</dd>
              <dt>Equity</dt><dd>{money(a.equity, a.currency)}</dd>
              <dt>Floating P/L</dt><dd className={tone(a.floating_pl)}>{signed(a.floating_pl)}</dd>
              <dt>Today's P/L</dt><dd className={tone(a.daily_pl)}>{signed(a.daily_pl)}</dd>
              <dt>Used / free margin</dt>
              <dd>{money(a.margin_used)} / {money(a.margin_free)}</dd>
              <dt>Drawdown</dt><dd>{pct(a.drawdown_pct)}</dd>
              <dt>Open risk</dt><dd>{money(a.open_risk)} · {a.open_positions ?? 0} positions</dd>
              <dt>Heartbeat</dt><dd>{ago(a.heartbeat_age_s)}</dd>
              <dt>Trading</dt><dd>{a.trading_enabled ? "enabled" : "disabled"}</dd>
            </dl>
          </Card>
        ))}
      </div>

      <div className="section">
        <Card title="Market" right={<span className="muted">last completed M5 bar</span>}>
          {!mk.data ? <Empty>{mk.error ?? "Loading…"}</Empty> : (
            <table>
              <thead><tr><th>Instrument</th><th>Broker</th><th className="num">Price</th>
                <th className="num">Spread</th><th>D1</th><th>H4</th><th>H1</th><th>M15</th>
                <th>M5</th><th>Direction</th><th>Next high-impact news</th><th /></tr></thead>
              <tbody>
                {mk.data.instruments.flatMap((i: Any) => i.brokers.map((b: Any, n: number) => (
                  <tr key={`${i.instrument}-${b.broker}`}>
                    <td>{n === 0 ? <b>{i.instrument}</b> : ""}</td>
                    <td>{b.broker} <span className="muted">{b.symbol}</span></td>
                    <td className="num">{price(b.price)}</td>
                    <td className="num">{b.spread_points ?? "–"}</td>
                    {["D1", "H4", "H1", "M15", "M5"].map((tf) => <td key={tf}>
                      <Bias v={b.biases[tf]} /></td>)}
                    <td><Badge kind={b.htf === "neutral" ? "" : b.htf === "bullish" ? "ok" : "bad"}>
                      {b.htf === "neutral" ? "not aligned" : b.htf}</Badge></td>
                    <td>{n === 0 ? (i.news.in_blackout
                      ? <Badge kind="warn">blackout</Badge>
                      : i.news.next_high_impact
                        ? `${i.news.next_high_impact.title} · ${time(i.news.next_high_impact.at, true)}`
                        : <span className="muted">none scheduled</span>) : ""}</td>
                    <td>{b.fresh ? "" : <Badge kind="warn">stale</Badge>}</td>
                  </tr>)))}
              </tbody>
            </table>)}
        </Card>
      </div>

      <div className="section">
        <Card title="High-impact news (next 72 h)">
          {!nw.data?.length ? <Empty>No high-impact events loaded. Import a calendar
            (README: Economic calendar).</Empty> : (
            <table>
              <thead><tr><th>Time</th><th>Currency</th><th>Event</th><th>Category</th>
                <th className="num">Forecast</th><th className="num">Previous</th>
                <th className="num">Actual</th></tr></thead>
              <tbody>{nw.data.map((e: Any) => (
                <tr key={e.id}><td>{time(e.at_utc, true)}</td><td>{e.currency}</td>
                  <td>{e.title}</td><td className="muted">{e.category}</td>
                  <td className="num">{e.forecast ?? "–"}</td>
                  <td className="num">{e.previous ?? "–"}</td>
                  <td className="num">{e.actual ?? "–"}</td></tr>))}</tbody>
            </table>)}
        </Card>
      </div>
    </>
  );
}
