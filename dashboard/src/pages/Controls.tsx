import { useEffect, useState, type ReactNode } from "react";
import { api } from "../api";
import { Banners } from "./Overview";
import { Badge, Card, Confirm, Empty, Switch } from "../ui";
import { usePoll } from "../util";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;

type Pending = { title: string; text: ReactNode; danger?: boolean; needReason?: boolean;
  confirmLabel?: string; run: (reason: string) => Promise<unknown> };

const LIMIT_FIELDS: [string, string, string][] = [
  ["risk_per_trade_pct", "Risk per trade", "%"],
  ["max_combined_open_risk_pct", "Max combined open risk", "%"],
  ["max_daily_loss_pct", "Max daily loss", "%"],
  ["max_drawdown_pct", "Max drawdown", "%"],
  ["max_open_trades", "Max open trades", ""],
  ["max_trades_per_instrument", "Max trades per instrument", ""],
  ["max_consecutive_losses", "Max consecutive losses", ""],
  ["min_risk_reward", "Min risk/reward", "R"],
  ["max_spread_points", "Default max spread", "points"],
  ["max_slippage_points", "Default max slippage", "points"],
  ["news_blackout_before_min", "News blackout before", "min"],
  ["news_blackout_after_min", "News blackout after", "min"],
];

function AccountSwitches({ acc, operator, ask, reload }: { acc: Any; operator: boolean;
  ask: (p: Pending) => void; reload: () => void }) {
  const syms = usePoll(() => api.get<Any[]>(`/accounts/${acc.id}/symbols`), 30000, [acc.id]);
  return (
    <Card title={`${acc.broker} · ${acc.login}`} right={<Badge kind={acc.mode === "demo"
      ? "info" : "bad"}>{acc.mode}</Badge>}>
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
        <span>Trading on this account</span>
        <Switch on={acc.trading_enabled} disabled={!operator} onChange={(v) => ask({
          title: `${v ? "Enable" : "Disable"} trading on ${acc.broker} ${acc.login}?`,
          text: v ? "New signals on this account may be traded." : "No new trades on this account. Open positions stay protected.",
          run: () => api.put(`/accounts/${acc.id}/trading`, { enabled: v }).then(reload),
        })} />
      </div>
      {!syms.data ? <Empty>Loading…</Empty> : (
        <table><tbody>{syms.data.map((s: Any) => (
          <tr key={s.instrument}><td>{s.instrument}</td><td className="muted">{s.symbol}</td>
            <td className="num">
              <Switch on={s.trading_enabled} disabled={!operator} onChange={(v) => ask({
                title: `${v ? "Enable" : "Disable"} ${s.instrument} on ${acc.broker}?`,
                text: `${s.symbol}: ${v ? "may be traded" : "no new trades"}.`,
                run: () => api.put(`/accounts/${acc.id}/symbols/${s.instrument}/trading`,
                  { enabled: v }).then(syms.refresh),
              })} /></td></tr>))}</tbody></table>)}
    </Card>
  );
}

function RiskLimits({ operator, ask }: { operator: boolean; ask: (p: Pending) => void }) {
  const st = usePoll(() => api.get<Any>("/risk/status"), 30000);
  const lim = st.data?.limits;
  const [form, setForm] = useState<Record<string, string>>({});
  useEffect(() => {
    if (lim) setForm(Object.fromEntries(LIMIT_FIELDS.map(([k]) => [k, lim[k] === null
      ? "" : String(Number(lim[k]))])));
  }, [lim?.id]);   // eslint-disable-line react-hooks/exhaustive-deps
  if (!lim) return <Card title="Risk limits"><Empty>{st.error ?? "Loading…"}</Empty></Card>;
  const changes = Object.fromEntries(LIMIT_FIELDS.flatMap(([k]) => {
    const was = lim[k] === null ? "" : String(Number(lim[k]));
    return form[k] !== undefined && form[k] !== was && form[k] !== "" ? [[k, Number(form[k])]] : [];
  }));
  return (
    <Card title={`Risk limits · version ${lim.version}`} right={lim.approved
      ? <Badge kind="ok">approved</Badge> : <Badge kind="warn">not approved</Badge>}>
      <table><tbody>{LIMIT_FIELDS.map(([k, label, unit]) => (
        <tr key={k}><td>{label}</td><td className="num">
          <input type="number" step="any" value={form[k] ?? ""} disabled={!operator}
            onChange={(e) => setForm({ ...form, [k]: e.target.value })} /></td>
          <td className="muted">{unit}</td></tr>))}</tbody></table>
      <div className="row" style={{ marginTop: 12 }}>
        <button className="btn primary" disabled={!operator || !Object.keys(changes).length}
          onClick={() => ask({
            title: "Save new risk limits?",
            text: <>Creates version {lim.version + 1}, <b>unapproved</b>: enforced trading stops
              until it is approved. Changes: {Object.entries(changes).map(([k, v]) =>
                `${k} = ${v}`).join(", ")}</>,
            run: () => api.put("/risk/limits", changes).then(st.refresh),
          })}>Save as new version</button>
        <button className="btn" disabled={!operator || lim.approved} onClick={() => ask({
          title: `Approve risk limits v${lim.version}?`,
          text: `Risk ${lim.risk_per_trade_pct}% per trade, ${lim.max_combined_open_risk_pct}% combined, ${lim.max_daily_loss_pct}% daily loss, ${lim.max_drawdown_pct}% drawdown.`,
          run: () => api.post(`/risk/limits/${lim.id}/approve`).then(st.refresh),
        })}>Approve</button>
      </div>
    </Card>
  );
}

export default function Controls({ operator }: { operator: boolean }) {
  const ov = usePoll(() => api.get<Any>("/dashboard/overview"), 5000);
  const accounts = usePoll(() => api.get<Any[]>("/accounts"), 15000);
  const [pending, setPending] = useState<Pending | null>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const c = ov.data?.controls;

  async function confirm(reason: string) {
    if (!pending) return;
    const p = pending;
    setPending(null);
    try {
      await p.run(reason);
      setMsg({ ok: true, text: `${p.title.replace(/\?$/, "")}: done.` });
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    }
    ov.refresh();
    accounts.refresh();
  }

  return (
    <>
      <div className="topbar"><h1>Controls & risk</h1>
        {!operator && <Badge kind="warn">view only: operator role needed to change</Badge>}</div>
      {ov.data && <Banners o={ov.data} />}
      {msg && <div className={`banner ${msg.ok ? "" : "bad"}`} onClick={() => setMsg(null)}
        style={msg.ok ? { borderColor: "#2a5a34", background: "#12261a" } : undefined}>
        {msg.text}</div>}

      <div className="grid g2">
        <Card title="Automated trading">
          {!c ? <Empty>Loading…</Empty> : (<>
            <div className="row" style={{ justifyContent: "space-between", marginBottom: 14 }}>
              <span>Automated trading <span className="muted">({c.mode})</span></span>
              <Switch on={c.auto_trading && !c.emergency_stop} disabled={!operator}
                onChange={(v) => setPending(v ? {
                  title: "Enable automated trading?",
                  text: "Confirmed signals will be risk-checked and traded on enabled accounts and instruments.",
                  run: () => api.post("/controls/enable"),
                } : {
                  title: "Disable automated trading?",
                  text: "No new trades. Open positions stay protected and monitored.",
                  run: () => api.post("/controls/disable"),
                })} />
            </div>
            <div className="row">
              {!c.emergency_stop ? (
                <button className="btn danger" disabled={!operator} onClick={() => setPending({
                  title: "Emergency stop?", danger: true, needReason: true,
                  confirmLabel: "Stop new trades",
                  text: "Blocks all new entries immediately. Open positions are NOT closed and stay protected.",
                  run: (r) => api.post("/controls/emergency-stop", { reason: r }),
                })}>Emergency stop</button>
              ) : (
                <button className="btn" disabled={!operator} onClick={() => setPending({
                  title: "Reset the emergency stop?",
                  text: "Clears the stop (and any close-all request). Automated trading stays off until you enable it.",
                  run: () => api.post("/controls/emergency-stop/reset"),
                })}>Reset emergency stop</button>
              )}
              <button className="btn danger" disabled={!operator} onClick={() => setPending({
                title: "Close ALL positions?", danger: true, needReason: true,
                confirmLabel: "Close everything",
                text: "Emergency stop plus: every position opened by this system is closed at market at both brokers.",
                run: (r) => api.post("/controls/close-all", { reason: r }),
              })}>Close all positions</button>
            </div>
          </>)}
        </Card>
        <RiskLimits operator={operator} ask={setPending} />
      </div>

      <div className="grid g2 section">
        {(accounts.data ?? []).filter((a: Any) => a.connection_status !== "unknown")
          .map((a: Any) => <AccountSwitches key={a.id} acc={a} operator={operator}
            ask={setPending} reload={accounts.refresh} />)}
      </div>

      {pending && <Confirm {...pending} onCancel={() => setPending(null)} onConfirm={confirm} />}
    </>
  );
}
