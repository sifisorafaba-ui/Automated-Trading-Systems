import { Fragment, useState } from "react";
import { api } from "../api";
import { Badge, Bias, Card, Empty } from "../ui";
import { price, time, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;

const STATUS_KIND: Record<string, "ok" | "bad" | "warn" | "info" | ""> = {
  executed: "ok", confirmed: "info", rejected: "bad", expired: "", detected: "warn",
  superseded: "warn",
};

const STRATEGY: Record<string, string> = { mtf_price_action: "Strict entry",
  early_entry: "Early entry" };

function Detail({ id }: { id: number }) {
  const sig = usePoll(() => api.get<Any>(`/signals/${id}`), 60000, [id]);
  const risk = usePoll(() => api.get<Any[]>(`/risk/decisions?signal_id=${id}`), 60000, [id]);
  const s = sig.data;
  if (!s) return <Empty>Loading…</Empty>;
  const d = s.decision_inputs ?? {};
  return (
    <div className="grid g2">
      <Card title="Why this signal">
        <dl className="kv">
          {s.rejection_reason && <><dt>Recorded reason</dt><dd>{s.rejection_reason}</dd></>}
          <dt>Setup identity</dt><dd>{s.opportunity ?? "–"}</dd>
          <dt>Higher timeframes</dt><dd>{d.htf?.reason ?? "–"}</dd>
          <dt>Setup</dt><dd>{d.setup?.type} at {time(d.setup?.time, true)}</dd>
          <dt>Setup level</dt><dd>{price(d.setup?.level ?? d.setup?.zone?.low)}</dd>
          <dt>M5 trigger</dt><dd>{(d.trigger?.patterns ?? []).join(", ") || "–"}</dd>
          <dt>Confirmations</dt><dd>{(d.confirmations ?? []).join(", ") || "–"}</dd>
          <dt>Nearest obstacle</dt>
          <dd>{d.levels?.nearest_obstacle ? `${d.levels.nearest_obstacle.source} ${price(
            d.levels.nearest_obstacle.low)}` : "none"}</dd>
          <dt>News</dt><dd>{d.news?.in_blackout ? "in blackout" : d.news?.next_high_impact
            ? `${d.news.next_high_impact.title} in ${d.news.next_high_impact.minutes_away} min`
            : "nothing scheduled"}</dd>
        </dl>
      </Card>
      <Card title="Risk decisions">
        {!risk.data?.length ? <Empty>No risk decision.</Empty> : risk.data.map((r: Any) => (
          <div key={r.id} style={{ marginBottom: 10 }}>
            <div className="row"><Badge kind={r.approved ? "ok" : "bad"}>
              {r.mode}: {r.approved ? "approved" : `rejected by ${r.rejected_by}`}</Badge>
              {r.volume && <span>{r.volume} lots · risk {r.risk_amount} ({r.risk_pct_of_equity}%)</span>}
            </div>
            {r.reason && <div className="muted" style={{ marginTop: 4 }}>{r.reason}</div>}
            <table style={{ marginTop: 6 }}><tbody>
              {Object.entries(r.checks ?? {}).map(([g, c]: [string, Any]) => (
                <tr key={g}><td>{g}</td><td>{c.passed ? <span className="pos">pass</span>
                  : <span className={c.enforced ? "neg" : "muted"}>
                    {c.enforced ? "fail" : "fail (not enforced)"}</span>}</td>
                  <td className="muted" style={{ whiteSpace: "normal" }}>{c.reason ?? ""}</td></tr>
              ))}</tbody></table>
          </div>))}
      </Card>
    </div>
  );
}

export default function Signals() {
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const q = usePoll(() => api.get<Any[]>(`/signals?limit=200${status ? `&status=${status}` : ""}`),
    10000, [status]);
  return (
    <>
      <div className="topbar">
        <h1>Signals</h1>
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">All</option><option value="confirmed">Confirmed</option>
          <option value="executed">Executed</option><option value="rejected">Rejected</option>
          <option value="expired">Expired</option>
          <option value="superseded">Superseded</option>
        </select>
        <span className="muted">Click a signal for its reasoning and risk checks.</span>
      </div>
      <Card>
        {!q.data ? <Empty>{q.error ?? "Loading…"}</Empty> : !q.data.length
          ? <Empty>No signals yet. The strategy needs D1, H4 and H1 to agree, an M15 setup and an
            M5 trigger.</Empty> : (
          <table>
            <thead><tr><th>Time</th><th>Symbol</th><th>Side</th><th>Strategy</th><th>Setup</th><th>D1/H4/H1</th>
              <th className="num">Entry</th><th className="num">Stop</th>
              <th className="num">Target</th><th className="num">R:R</th><th>Status</th>
              <th>Reason</th></tr></thead>
            <tbody>{q.data.map((s: Any) => (<Fragment key={s.id}>
              <tr className="click" onClick={() => setOpen(open === s.id ? null : s.id)}>
                <td>{time(s.trigger_bar_time, true)}</td><td>{s.symbol}</td>
                <td className={s.direction === "BUY" ? "pos" : "neg"}>{s.direction}</td>
                <td className="muted">{STRATEGY[s.strategy] ?? s.strategy}</td>
                <td>{s.setup_type.replace("_", " ")}</td>
                <td><Bias v={s.htf_bias.d1} /> / <Bias v={s.htf_bias.h4} /> / <Bias v={s.htf_bias.h1} /></td>
                <td className="num">{price(s.entry)}</td><td className="num">{price(s.stop_loss)}</td>
                <td className="num">{price(s.take_profit)}</td>
                <td className="num">{s.risk_reward ?? "–"}</td>
                <td><Badge kind={STATUS_KIND[s.status] ?? ""}>{s.status}</Badge></td>
                <td className="muted" style={{ whiteSpace: "normal", maxWidth: 320 }}>
                  {s.why ?? ""}</td>
              </tr>
              {open === s.id && <tr><td colSpan={12}><Detail id={s.id} /></td></tr>}
            </Fragment>))}</tbody>
          </table>)}
      </Card>
    </>
  );
}
