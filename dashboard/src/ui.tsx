import { useState, type ReactNode } from "react";

export function Card({ title, right, children }: { title?: ReactNode; right?: ReactNode;
  children: ReactNode }) {
  return (
    <section className="card">
      {title && <h2><span>{title}</span>{right}</h2>}
      {children}
    </section>
  );
}

export function Stat({ label, value, sub, cls = "" }: { label: string; value: ReactNode;
  sub?: ReactNode; cls?: string }) {
  return (
    <div className="card stat">
      <div className="label">{label}</div>
      <div className={`value ${cls}`}>{value}</div>
      {sub !== undefined && <div className="sub">{sub}</div>}
    </div>
  );
}

export function Badge({ kind = "", children }: { kind?: "ok" | "bad" | "warn" | "info" | "";
  children: ReactNode }) {
  return <span className={`badge ${kind}`}>{children}</span>;
}

export function Switch({ on, disabled, onChange, title }: { on: boolean; disabled?: boolean;
  onChange: (v: boolean) => void; title?: string }) {
  return (
    <button type="button" className={`switch ${on ? "on" : ""}`} disabled={disabled}
      title={title} aria-pressed={on} onClick={() => onChange(!on)} />
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

/** Confirmation dialog; with `needReason` the user must type a reason first. */
export function Confirm({ title, text, danger, needReason, confirmLabel = "Confirm", onCancel,
  onConfirm }: { title: string; text: ReactNode; danger?: boolean; needReason?: boolean;
  confirmLabel?: string; onCancel: () => void; onConfirm: (reason: string) => void }) {
  const [reason, setReason] = useState("");
  return (
    <div className="backdrop" onClick={onCancel}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h3>{title}</h3>
        <p>{text}</p>
        {needReason && <input type="text" autoFocus placeholder="Reason (required)"
          value={reason} onChange={(e) => setReason(e.target.value)} />}
        <div className="row" style={{ justifyContent: "flex-end" }}>
          <button className="btn" onClick={onCancel}>Cancel</button>
          <button className={`btn ${danger ? "danger" : "primary"}`}
            disabled={needReason && reason.trim().length < 3}
            onClick={() => onConfirm(reason.trim())}>{confirmLabel}</button>
        </div>
      </div>
    </div>
  );
}

export function Bias({ v }: { v: string | null | undefined }) {
  return <span className={`bias-${v ?? "neutral"}`}>{v ?? "–"}</span>;
}
