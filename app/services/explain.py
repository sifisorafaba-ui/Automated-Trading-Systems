"""Decisions and refusals in plain words for the dashboard.

Codes are the strategy's NoTrade reasons and the stored rejection reasons; an unknown one is
shown as it is, never hidden.
"""

import re

SETUP = {"bos_retest": "break and retest", "zone_rejection": "zone rejection"}

# How a stored rejection reason starts -> label. First match wins.
CATEGORIES = [
    ("target_blocked", "Too little room to the target"),
    ("stop_too_wide", "Stop would be too wide"),
    ("no_target", "No target meets the minimum reward"),
    ("superseded", "Setup already traded"),
    ("risk: controls", "Trading switched off"),
    ("risk: settings_approved", "Risk limits not approved"),
    ("risk: signal_state", "Signal too old or already used"),
    ("risk: quote_fresh", "Price too old"),
    ("risk: news_blackout", "News blackout"),
    ("risk: spread", "Spread too wide"),
    ("risk: price_vs_levels", "Price already passed the stop or target"),
    ("risk: risk_reward", "Too little reward at the live price"),
    ("risk: sizing", "Trade size not possible within the risk"),
    ("risk: open_trades", "Too many open trades"),
    ("risk: consecutive_losses", "Stopped after consecutive losses"),
    ("risk: daily_loss", "Daily loss limit"),
    ("risk: drawdown", "Drawdown limit"),
    ("risk: portfolio_risk", "Combined risk limit"),
    ("risk: correlation", "Related positions limit"),
    ("risk: margin", "Not enough free margin"),
    ("position already open", "Position already open"),
    ("unknown position", "Another copy of the bot may be running"),
    ("not sent", "Stopped before sending"),
    ("the order was never sent", "Stopped before sending"),
    ("broker", "Refused by the broker"),
    ("refused by the broker", "Refused by the broker"),
    ("no trace of the order", "Order never reached the broker"),
]


def category(reason: str | None) -> str:
    r = (reason or "").strip()
    for prefix, label in CATEGORIES:
        if r.startswith(prefix):
            return label
    return r.split(":")[0][:60] or "Not recorded"


def rejection(reason: str | None) -> str:
    r = reason or ""
    if m := re.match(r"target_blocked: nearest (\S+) zone leaves (-?[\d.]+)R, need ([\d.]+)R", r):
        zone, room = m[1].replace("_", " "), float(m[2])
        left = f"leaves only {room:.2f}R" if room > 0 else "is right in the way"
        return (f"Setup and trigger found, but a nearby level ({zone}) {left}; "
                f"{float(m[3]):g}R is needed")
    if m := re.match(r"stop_too_wide: ([\d.]+) x H1 ATR > ([\d.]+)", r):
        return (f"Setup and trigger found, but the stop would be too wide "
                f"({float(m[1]):.1f} times the usual hourly range, max {float(m[2]):g})")
    label = category(r)
    rest = re.sub(r"^(risk: \w+: |superseded: |not sent: )", "", r)
    return label if rest in ("", label) else f"{label}: {rest}"


def decision(outcome: str, d: dict) -> dict:
    """{state, text}. state: waiting | prepared | rejected | confirmed | blocked."""
    h, s = d.get("htf") or {}, d.get("setup") or {}
    side = {"BUY": "up", "SELL": "down"}.get(d.get("direction"), "the same way")
    kind = SETUP.get(s.get("type"), s.get("type"))
    if outcome == "htf_not_aligned":
        return {"state": "waiting", "text": "Trends don't agree: "
                f"D1 {h.get('d1')}, H4 {h.get('h4')}, H1 {h.get('h1')}"}
    if outcome == "no_m15_setup":
        return {"state": "waiting", "text": f"D1, H4 and H1 all point {side}; waiting for a "
                                            "setup on the 15-minute chart"}
    if outcome == "waiting_for_m5_trigger":
        miss = "" if d.get("m5_close_beyond_ema20", True) else \
            "; price is on the wrong side of the M5 average (EMA20)"
        return {"state": "prepared", "text": f"{d.get('direction')} setup ready ({kind}); "
                                             f"waiting for a 5-minute confirmation candle{miss}"}
    if outcome == "stale_data":
        return {"state": "blocked", "text": "Prices are not up to date on "
                + ", ".join(d.get("stale") or ["some charts"])}
    if outcome == "insufficient_data":
        return {"state": "blocked", "text": "Not enough price history yet"}
    if outcome == "signal_rejected":
        return {"state": "rejected", "text": rejection(d.get("rejection"))}
    if outcome == "signal_confirmed":
        return {"state": "confirmed", "text": f"{d.get('direction')} signal confirmed ({kind})"}
    return {"state": "waiting", "text": outcome.replace("_", " ")}
