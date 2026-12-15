import { useState, type ReactNode } from "react";
import { api } from "../api";
import { Badge, Card, Confirm, Empty, Switch } from "../ui";
import { pct, signed, time, tone, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;

const PERIODS: [number, string][] = [[7, "7 days"], [30, "30 days"], [90, "90 days"],
  [3650, "All time"]];
const r = (v: Any, digits = 2) => (v === null || v === undefined ? "–"
  : `${signed(v, digits)}R`);

const ROWS: [string, (s: Any) => ReactNode][] = [
  ["Signals found", (s) => s.signals.total],
  ["Rejected", (s) => s.signals.rejected ?? 0],
  ["Superseded by another strategy", (s) => s.signals.superseded ?? 0],
  ["Expired", (s) => s.signals.expired ?? 0],
  ["Trades opened", (s) => s.performance.opened],
  ["Trades closed", (s) => s.performance.trades],
  ["Win rate", (s) => (s.performance.win_rate === null ? "–"
    : pct(s.performance.win_rate * 100, 0))],
  ["Average result per trade", (s) => <span className={tone(s.performance.avg_r)}>
    {r(s.performance.avg_r)}</span>],
  ["Total result", (s) => <span className={tone(s.performance.total_r)}>
    {r(s.performance.total_r)}</span>],
  ["Profit factor", (s) => s.performance.profit_factor ?? "–"],
  ["Largest fall from a peak", (s) => (s.performance.max_drawdown_r === null ? "–"
    : `${Number(s.performance.max_drawdown_r).toFixed(2)}R`)],
  ["Average slippage (plus = worse)", (s) => r(s.performance.avg_slippage_r, 3)],
];

function Parameters({ s }: { s: Any }) {
  const [open, setOpen] = useState(false);
  if (!s.settings_version) return <div className="muted">No settings saved.</div>;
  return (<>
    <button className="btn sm" onClick={() => setOpen(!open)}>
      {open ? "Hide" : "Show"} settings</button>
    {open && <pre className="json">{JSON.stringify({ entry: s.parameters,
      trade_management: s.trade_management }, null, 2)}</pre>}
  </>);
}

export default function Strategies({ operator }: { operator: boolean }) {
  const [days, setDays] = useState(90);
  const q = usePoll(() => api.get<Any>(`/strategies?days=${days}`), 15000, [days]);
  const [ask, setAsk] = useState<{ s: Any; on: boolean } | null>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const list: Any[] = q.data?.strategies ?? [];

  async function confirm(reason: string) {
    if (!ask) return;
    const { s, on } = ask;
    setAsk(null);
    try {
      await api.put(`/strategies/${s.name}/trading`, { enabled: on, reason: reason || null });
      setMsg({ ok: true, text: `${s.title}: trading switched ${on ? "on" : "off"}.` });
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    }
    q.refresh();
  }

  return (
    <>
      <div className="topbar"><h1>Strategies</h1>
        <select value={days} onChange={(e) => setDays(Number(e.target.value))}
          aria-label="Period">
          {PERIODS.map(([d, label]) => <option key={d} value={d}>{label}</option>)}</select>
        {!operator && <Badge kind="warn">view only: operator role needed to change</Badge>}</div>
      {msg && <div className={`banner ${msg.ok ? "good" : "bad"}`} onClick={() => setMsg(null)}>
        {msg.text}</div>}
      {!q.data ? <Empty>{q.error ?? "Loading…"}</Empty> : (<>
        <div className="grid g2">{list.map((s) => (
          <Card key={s.name} title={s.title} right={<span className="row">
            <Badge kind={s.enabled ? "ok" : s.tradable ? "warn" : "bad"}>
              {s.enabled ? "on" : s.tradable ? "off" : "not allowed"}</Badge>
            <Switch on={s.enabled} disabled={!operator || !s.tradable}
              title={s.tradable ? `Trading by ${s.title}` : s.why_not}
              onChange={(on) => setAsk({ s, on })} /></span>}>
            <p className="first">{s.summary}</p>
            {!s.tradable && <p className="neg">Can't be switched on: {s.why_not}.</p>}
            <p className="muted">{s.evidence}</p>
            <dl className="kv">
              <dt>Rules version</dt><dd>{s.rules_version ?? "–"}</dd>
              <dt>Settings version</dt><dd>{s.settings_version
                ? `${s.settings_version} (${s.settings_hash})` : "–"}</dd>
              <dt>Last switched</dt><dd>{s.switched_at
                ? `${time(s.switched_at, true)} by ${s.switched_by}` : "never"}</dd>
            </dl>
            <div className="section"><Parameters s={s} /></div>
          </Card>))}</div>

        <div className="section"><Card title="Side by side">
          <table>
            <thead><tr><th />{list.map((s) => <th key={s.name} className="num">{s.title}</th>)}
            </tr></thead>
            <tbody>{ROWS.map(([label, f]) => <tr key={label}><td>{label}</td>
              {list.map((s) => <td key={s.name} className="num">{f(s)}</td>)}</tr>)}</tbody>
          </table>
          <p className="muted">R is the amount risked on one trade. With fewer than about 30 closed
            trades these figures are mostly luck.</p>
        </Card></div>

        <div className="section"><Card title="Why signals were not traded">
          {list.every((s) => !s.not_traded.length) ? <Empty>No rejected signals in this
            period.</Empty> : (
            <table>
              <thead><tr><th>Strategy</th><th>Reason</th><th className="num">Signals</th></tr></thead>
              <tbody>{list.flatMap((s) => s.not_traded.map((n: Any) => (
                <tr key={s.name + n.reason}><td className="muted">{s.title}</td><td>{n.reason}</td>
                  <td className="num">{n.count}</td></tr>)))}</tbody>
            </table>)}
        </Card></div>
      </>)}
      {ask && <Confirm title={`Switch ${ask.s.title} ${ask.on ? "on" : "off"}?`}
        needReason={!ask.on} danger={!ask.on} confirmLabel={ask.on ? "Switch on" : "Switch off"}
        text={ask.on ? "Its signals may be traded again, if automated trading is on and every risk check passes."
          : "No new trades from this strategy. Open positions stay protected and monitored."}
        onCancel={() => setAsk(null)} onConfirm={confirm} />}
    </>
  );
}
