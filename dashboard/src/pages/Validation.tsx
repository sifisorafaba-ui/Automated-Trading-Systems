import { api } from "../api";
import { Badge, Card, Empty, Stat } from "../ui";
import { usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const KIND: Record<string, "ok" | "bad" | "warn" | "info"> = {
  PASS: "ok", FAIL: "bad", WARN: "warn", PENDING: "info",
};
const GROUP: Record<string, string> = {
  "13.1": "Spec 13.1 go-live criteria", ops: "Operations", security: "Security",
};

function Forward({ acc }: { acc: Any }) {
  const f = usePoll(() => api.get<Any>(`/validation/forward/${acc.id}`), 60000, [acc.id]);
  const r = f.data;
  if (!r) return <Card title={`${acc.broker} ${acc.login}`}><Empty>{f.error ?? "Loading…"}</Empty></Card>;
  const res = r.results, ex = r.execution, p = r.parity;
  const ci = res.expectancy_r_ci95 ? `(${res.expectancy_r_ci95.join(", ")})` : "–";
  return (
    <Card title={`${r.account.broker} ${r.account.login}: ${r.days} days of demo trading`}>
      <div className="grid g4">
        <Stat label="Closed trades" value={res.trades} />
        <Stat label="Expectancy" value={res.expectancy_r == null ? "–" : `${res.expectancy_r}R`}
          sub={`95% interval ${ci}`} />
        <Stat label="Stops confirmed" value={`${ex.stops_confirmed}/${ex.opened}`}
          sub={ex.stop_confirm_seconds_max == null ? "" : `max ${ex.stop_confirm_seconds_max}s`} />
        <Stat label="Parity with replay" value={p?.agreement_pct == null ? "–" : `${p.agreement_pct}%`}
          sub={r.parity_report ?? "no forward report yet"} />
      </div>
      <p className="muted" style={{ whiteSpace: "normal" }}>{r.consistency}</p>
      <table>
        <tbody>
          <tr><td>Slippage (points, avg / worst)</td><td>{ex.slippage_points_avg ?? "–"} / {ex.slippage_points_worst ?? "–"}</td></tr>
          <tr><td>Max risk per trade</td><td>{ex.risk_pct_max ?? "–"}% (limit {ex.risk_limit_pct}%)</td></tr>
          <tr><td>Partial fills / broker rejections</td><td>{ex.partial_fills} / {ex.broker_rejections}</td></tr>
          <tr><td>Stop failures / emergency closes</td><td>
            <Badge kind={ex.stop_verification_failures || ex.emergency_closes ? "bad" : "ok"}>
              {ex.stop_verification_failures} / {ex.emergency_closes}</Badge></td></tr>
          <tr><td>Signals</td><td>{r.signals.signals} {JSON.stringify(r.signals.by_status)}</td></tr>
        </tbody>
      </table>
    </Card>
  );
}

export default function Validation() {
  const rd = usePoll(() => api.get<Any>("/validation/readiness"), 60000);
  const accounts = usePoll(() => api.get<Any[]>("/accounts"), 60000);
  const r = rd.data;
  let group = "";
  return (
    <>
      <div className="topbar"><h1>Validation</h1></div>
      {!r ? <Empty>{rd.error ?? "Loading…"}</Empty> : (
        <Card title="Readiness for controlled live use" right={
          <Badge kind={r.ready_for_controlled_live_use ? "ok" : "bad"}>
            {r.ready_for_controlled_live_use ? "criteria met" : "not ready"}</Badge>}>
          <p className="muted">{Object.entries(r.counts).map(([k, v]) => `${k} ${v}`).join(" · ")}.
            {" "}{r.note}</p>
          <table>
            <tbody>{r.checks.map((c: Any) => {
              const head = c.group !== group;
              group = c.group;
              return [
                head && <tr key={`g${c.group}`}><th colSpan={2}>{GROUP[c.group] ?? c.group}</th></tr>,
                <tr key={c.id}>
                  <td style={{ width: 90 }}><Badge kind={KIND[c.status]}>{c.status}</Badge></td>
                  <td style={{ whiteSpace: "normal" }}><div>{c.title}</div>
                    <div className="muted">{c.evidence.join(" · ")}</div></td>
                </tr>,
              ];
            })}</tbody>
          </table>
        </Card>
      )}
      <div className="section grid g2">
        {(accounts.data ?? []).filter((a: Any) => a.is_active !== false)
          .map((a: Any) => <Forward key={a.id} acc={a} />)}
      </div>
    </>
  );
}
