import { api } from "../api";
import { Badge, Card, Empty } from "../ui";
import { time, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const s = (v: number | null | undefined) => (v === null || v === undefined ? "–"
  : `${v.toFixed(2)} s`);
const ms = (v: number | null | undefined) => (v === null || v === undefined ? "–"
  : v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${Math.round(v)} ms`);

function Head({ first }: { first: string }) {
  return <thead><tr><th>{first}</th><th className="num">Typical</th>
    <th className="num">95% within</th><th className="num">99% within</th>
    <th className="num">Count</th></tr></thead>;
}

/** Time from a bar closing to a verified stop, per broker. */
export function Speed() {
  const q = usePoll(() => api.get<Any>("/dashboard/latency"), 15000);
  if (!q.data) return <Card title="Speed"><Empty>{q.error ?? "Loading…"}</Empty></Card>;
  return (
    <div className="grid g2">{q.data.workers.map((w: Any) => {
      const m = w.market;
      const bars = Object.entries(m?.detect_s ?? {}) as [string, Any][];
      return (
        <Card key={w.account_id} title={`Speed · ${w.broker}`} right={w.since
          && <span className="muted">since {time(w.since, true)}</span>}>
          {!m ? <Empty>The worker has not reported yet.</Empty> : (
            <table><Head first="After a bar closes" /><tbody>
              {bars.map(([tf, v]) => <tr key={tf}><td>{tf} bar stored</td>
                <td className="num">{s(v.p50)}</td><td className="num">{s(v.p95)}</td>
                <td className="num">{s(v.p99)}</td><td className="num">{v.n}</td></tr>)}
              <tr><td>Strategy decided</td><td className="num">{s(m.decide_s?.p50)}</td>
                <td className="num">{s(m.decide_s?.p95)}</td>
                <td className="num">{s(m.decide_s?.p99)}</td>
                <td className="num">{m.decide_s?.n ?? 0}</td></tr>
            </tbody></table>)}
          <div className="section">{!w.orders.n ? <Empty>Order speed appears after the first
            order.</Empty> : (
            <table><Head first="Placing an order" /><tbody>
              {w.orders.stages.map((x: Any) => <tr key={x.stage}><td>{x.label}{" "}
                {x.where === "broker" && <Badge>broker</Badge>}</td>
                <td className="num">{ms(x.p50)}</td><td className="num">{ms(x.p95)}</td>
                <td className="num">{ms(x.p99)}</td><td className="num">{x.n}</td></tr>)}
              <tr><td><b>This app in total</b></td><td className="num">{ms(w.orders.local_ms.p50)}</td>
                <td className="num">{ms(w.orders.local_ms.p95)}</td>
                <td className="num">{ms(w.orders.local_ms.p99)}</td>
                <td className="num">{w.orders.n}</td></tr>
              <tr><td><b>Waiting for the broker</b></td>
                <td className="num">{ms(w.orders.broker_ms.p50)}</td>
                <td className="num">{ms(w.orders.broker_ms.p95)}</td>
                <td className="num">{ms(w.orders.broker_ms.p99)}</td>
                <td className="num">{w.orders.n}</td></tr>
            </tbody></table>)}</div>
        </Card>);
    })}</div>
  );
}

export function Versions() {
  const q = usePoll(() => api.get<Any>("/system/config"), 60000);
  const c = q.data;
  return (
    <Card title="Versions and settings in force">
      {!c ? <Empty>{q.error ?? "Loading…"}</Empty> : (
        <dl className="kv">
          <dt>Analysis engine</dt><dd>{c.analysis_version}</dd>
          <dt>Database schema</dt><dd>{c.database_schema ?? "–"}</dd>
          <dt>Risk limits</dt><dd>{c.risk_limits ? `version ${c.risk_limits.version}, ${
            c.risk_limits.approved ? "approved" : "not approved"}` : "none"}</dd>
          {Object.entries(c.settings).map(([k, v]) => [
            <dt key={k}>{k}</dt>, <dd key={`${k}v`}>{String(v)}</dd>])}
        </dl>)}
    </Card>
  );
}
