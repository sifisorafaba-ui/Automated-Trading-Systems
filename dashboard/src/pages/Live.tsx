import { api } from "../api";
import { Badge, Card, Empty } from "../ui";
import { ago, price, time, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
type Kind = "ok" | "bad" | "warn" | "info" | "";

const STATE: Record<string, [Kind, string]> = {
  waiting: ["", "waiting"], prepared: ["info", "setup ready"], confirmed: ["ok", "signal"],
  rejected: ["warn", "rejected"], blocked: ["bad", "blocked"],
};
const secs = (iso: string | null, now: string) =>
  iso ? Math.max(0, Math.round((Date.parse(now) - Date.parse(iso)) / 1000)) : null;

/** What each market is waiting for, and anything that would stop a trade right now. */
export default function Live() {
  const q = usePoll(() => api.get<Any>("/dashboard/diagnostics"), 5000);
  const d = q.data;
  return (
    <>
      <div className="topbar"><h1>Live status</h1>
        <span className="muted">Why the bot is or isn't trading, updated every few seconds.</span>
        {q.error && d && <span className="error">refresh failed: {q.error}</span>}</div>
      {!d ? <Empty>{q.error ?? "Loading…"}</Empty> : (<>
        {d.stops.length > 0 && <div className="banner warn">
          No new trades on any market: {d.stops.join("; ")}.</div>}
        <Card title="Markets">
          <table className="wraps">
            <thead><tr><th>Market</th><th>Status</th><th>What the strategy says</th>
              <th className="num">Price</th><th>Price age</th><th>Last M5 bar closed</th>
              <th>Last analysis</th><th className="num">Decided after</th></tr></thead>
            <tbody>{d.markets.map((m: Any) => {
              const [kind, label] = STATE[m.decision?.state] ?? ["", "no decision yet"];
              const stopped = m.stops.length > 0;
              return (
                <tr key={`${m.account_id}${m.symbol}`}>
                  <td><b>{m.instrument}</b><div className="muted">{m.broker}</div></td>
                  <td><Badge kind={stopped ? "bad" : kind}>{stopped ? "stopped" : label}</Badge></td>
                  <td className="wrap">
                    {m.stops.map((s: string) => <div key={s} className="neg">{s}</div>)}
                    <div className={stopped ? "muted" : ""}>{m.decision?.text
                      ?? "The worker has not evaluated this market since it started."}</div>
                  </td>
                  <td className="num">{price(m.bid)}</td>
                  <td>{m.tick_age_s === null ? "–"
                    : <span className={m.tick_age_s > 60 ? "neg" : ""}>
                      {ago(Math.max(0, Math.round(m.tick_age_s)))}</span>}</td>
                  <td>{time(m.last_bar_closed)}{!m.fresh && <> <Badge kind="warn">old</Badge></>}</td>
                  <td>{ago(secs(m.last_analysis, d.now))}
                    {m.analysis_behind && <> <Badge kind="warn">behind</Badge></>}</td>
                  <td className="num">{m.decision?.after_close_s === undefined
                    || m.decision?.after_close_s === null ? "–"
                    : m.decision.after_close_s > 300 ? "at start-up"
                      : `${m.decision.after_close_s} s`}</td>
                </tr>);
            })}</tbody>
          </table>
        </Card>
        <p className="muted">The strategy decides once per completed 5-minute bar. A price age
          that keeps growing means the market is closed or the terminal has lost its
          connection.</p>
      </>)}
    </>
  );
}
