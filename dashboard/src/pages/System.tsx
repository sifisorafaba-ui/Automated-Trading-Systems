import { useState } from "react";
import { api } from "../api";
import { Badge, Card, Empty } from "../ui";
import { Speed, Versions } from "./Speed";
import { ago, time, usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const SEV: Record<string, "ok" | "bad" | "warn" | "info" | ""> = {
  critical: "bad", error: "bad", warning: "warn", info: "info", debug: "",
};

export default function System() {
  const st = usePoll(() => api.get<Any>("/system/status"), 10000);
  const [debug, setDebug] = useState(false);
  const log = usePoll(() => api.get<Any[]>(`/audit?limit=150&include_debug=${debug}`), 10000,
    [debug]);
  const s = st.data;
  return (
    <>
      <div className="topbar"><h1>System</h1></div>
      {!s ? <Empty>{st.error ?? "Loading…"}</Empty> : (<>
        <div className="grid g2">
          <Card title="Broker workers">
            <table>
              <thead><tr><th>Broker</th><th>Connection</th><th>Heartbeat</th>
                <th>Algo Trading</th><th>Last error</th></tr></thead>
              <tbody>{s.workers.map((w: Any) => (
                <tr key={w.account_id}><td>{w.broker}</td>
                  <td><Badge kind={w.healthy ? "ok" : "bad"}>{w.connection === "connected" && !w.healthy ? "no heartbeat" : w.connection}</Badge></td>
                  <td>{ago(w.heartbeat_age_s)}</td>
                  <td>{w.algo_trading === null ? "–" : <Badge kind={w.algo_trading ? "ok" : "bad"}>
                    {w.algo_trading ? "on" : "off"}</Badge>}</td>
                  <td className="muted" style={{ whiteSpace: "normal" }}>{w.last_error ?? ""}</td>
                </tr>))}</tbody>
            </table>
          </Card>
          <Card title="Price data (M5)">
            <table>
              <thead><tr><th>Broker</th><th>Symbol</th><th>Last bar</th><th /></tr></thead>
              <tbody>{s.data.map((d: Any) => (
                <tr key={`${d.broker}${d.symbol}`}><td>{d.broker}</td><td>{d.symbol}</td>
                  <td>{time(d.last_m5, true)}</td>
                  <td>{d.fresh ? <Badge kind="ok">fresh</Badge> : <Badge kind="warn">stale</Badge>}</td>
                </tr>))}</tbody>
            </table>
          </Card>
        </div>
        <div className="section">
          <Card title="Errors and critical events (24 h)">
            {!s.recent_problems.length ? <Empty>None.</Empty> : (
              <table><tbody>{s.recent_problems.map((e: Any) => (
                <tr key={e.id}><td>{time(e.at, true)}</td>
                  <td><Badge kind={SEV[e.severity]}>{e.severity}</Badge></td>
                  <td>{e.source}</td><td>{e.action}</td>
                  <td style={{ whiteSpace: "normal" }}>{e.message}</td></tr>))}</tbody></table>)}
          </Card>
        </div>
      </>)}
      <div className="section"><Speed /></div>
      <div className="section"><Versions /></div>
      <div className="section">
        <Card title="Audit log" right={<label className="row" style={{ textTransform: "none" }}>
          <input type="checkbox" checked={debug} onChange={(e) => setDebug(e.target.checked)} />
          include routine decisions</label>}>
          {!log.data ? <Empty>Loading…</Empty> : (
            <table>
              <thead><tr><th>Time</th><th>Severity</th><th>Source</th><th>Action</th>
                <th>Who</th><th>Message</th></tr></thead>
              <tbody>{log.data.map((e: Any) => (
                <tr key={e.id}><td>{time(e.at, true)}</td>
                  <td><Badge kind={SEV[e.severity]}>{e.severity}</Badge></td>
                  <td className="muted">{e.source}</td><td>{e.action}</td>
                  <td className="muted">{e.actor ?? ""}</td>
                  <td style={{ whiteSpace: "normal" }}>{e.message}</td></tr>))}</tbody>
            </table>)}
        </Card>
      </div>
    </>
  );
}
