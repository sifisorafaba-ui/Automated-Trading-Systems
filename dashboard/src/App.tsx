import { useEffect, useState, type FormEvent } from "react";
import { api, setUnauthorizedHandler, type Me } from "./api";
import Overview from "./pages/Overview";
import Live from "./pages/Live";
import Signals from "./pages/Signals";
import Strategies from "./pages/Strategies";
import Trades from "./pages/Trades";
import Chart from "./pages/Chart";
import Controls from "./pages/Controls";
import System from "./pages/System";
import Validation from "./pages/Validation";

const PAGES = [
  ["overview", "Overview"], ["live", "Live status"], ["strategies", "Strategies"],
  ["signals", "Signals"], ["trades", "Trades & performance"],
  ["chart", "Chart"], ["controls", "Controls & risk"], ["system", "System"],
  ["validation", "Validation"],
] as const;
type Page = (typeof PAGES)[number][0];

function Login({ onDone }: { onDone: (me: Me) => void }) {
  const [username, setU] = useState("");
  const [password, setP] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.post("/auth/login", { username, password });
      onDone(await api.get<Me>("/auth/me"));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="login">
      <form className="card" onSubmit={submit}>
        <h1>Trading System</h1>
        <input type="text" placeholder="Username" autoComplete="username" value={username}
          onChange={(e) => setU(e.target.value)} autoFocus />
        <input type="password" placeholder="Password" autoComplete="current-password"
          value={password} onChange={(e) => setP(e.target.value)} />
        {error && <div className="error">{error}</div>}
        <button className="btn primary" disabled={busy || !username || !password}>Log in</button>
      </form>
    </div>
  );
}

export default function App() {
  const [me, setMe] = useState<Me | null | undefined>(undefined);
  const [page, setPage] = useState<Page>(() =>
    (PAGES.find(([k]) => `#${k}` === location.hash)?.[0] ?? "overview"));

  useEffect(() => {
    setUnauthorizedHandler(() => setMe(null));
    api.get<Me>("/auth/me").then(setMe).catch(() => setMe(null));
  }, []);
  useEffect(() => { location.hash = page; }, [page]);

  if (me === undefined) return null;
  if (me === null) return <Login onDone={setMe} />;
  const operator = me.role === "operator";

  async function logout() {
    await api.post("/auth/logout").catch(() => {});
    setMe(null);
  }

  return (
    <div className="shell">
      <nav className="side">
        <div className="brand">Trading System<small>Gold · US30 · NAS100</small></div>
        {PAGES.map(([k, label]) => (
          <button key={k} className={`nav ${page === k ? "on" : ""}`}
            onClick={() => setPage(k)}>{label}</button>
        ))}
        <div className="grow" />
        <div className="who">
          {me.username} · {me.role}
          {me.auth_enabled && <div><button className="btn sm" style={{ marginTop: 8 }}
            onClick={logout}>Log out</button></div>}
        </div>
      </nav>
      <main className="main">
        {page === "overview" && <Overview />}
        {page === "live" && <Live />}
        {page === "strategies" && <Strategies operator={operator} />}
        {page === "signals" && <Signals />}
        {page === "trades" && <Trades />}
        {page === "chart" && <Chart />}
        {page === "controls" && <Controls operator={operator} />}
        {page === "system" && <System />}
        {page === "validation" && <Validation />}
      </main>
    </div>
  );
}
