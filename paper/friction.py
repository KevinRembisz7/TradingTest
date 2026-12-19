#!/usr/bin/env python3
"""REAL-ISH ledgers: the same daily picks as the sim, replayed with real-world friction.

The sim (paper.py) fills at the quoted price + 1 cent and exits exactly at stops
and targets. A real Canadian cash/margin account would not. This rebuilds three
"real-ish" ledgers from the sim's own trade log (same stock, same entry time,
same stop and target, same exit reason), with these costs:

  FX        one-time CAD->USD conversion at the start: $2.00 (IBKR-style).
            (A bank conversion would cost about 1.5-2.5%; not modeled.)
  SPREAD    each fill pays a slippage s of the price:
              price tier: <$10 0.40%, <$50 0.15%, <$200 0.05%, else 0.03%
              + 5% of the opening-range width (wild opens = wide spreads)
            entry and 3:55 market exits pay s; stop exits pay 2s (stops fill
            in a fast tape); target exits fill at the limit (no slippage).
  FEES      IBKR Tiered-style: $0.0035 a share, $0.35 minimum, 1% maximum, per order
            (2 orders a trade). The Fixed plan's $1 minimum would roughly triple fees here.
  RISKDESK  re-sized by the Risk Desk's stressed 2% rule (riskdesk.size).
  MARGIN    MOONSHOT and MULTISHOT get 2x only while its account is at least $2,000
            (the usual margin-account minimum); below that it is cash only.
  SIZING    re-done on the real-ish account and real-ish entry price, so a
            trade that no longer fits (e.g. SAFE's 2% rule) is skipped.

    python3 paper/friction.py          # rebuild paper/ledger_real.json + print summary
"""
import json
import math
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "paper", "ledger_real.json")
SOURCES = (("SAFE", "ledger.json"), ("ALL-IN", "ledger_allin.json"), ("MOONSHOT", "ledger_moon.json"),
           ("MULTISHOT", "ledger_multi.json"), ("LIVESHOT", "ledger_live.json"), ("RISKDESK", "ledger_risk.json"))
START = 500.0
FX_FEE = 2.00
MARGIN_MIN = 2000.0


def tier(price):
    if price < 10:
        return 0.004
    if price < 50:
        return 0.0015
    if price < 200:
        return 0.0005
    return 0.0003


def slip(day):
    lo, hi = day.get("or_low"), day.get("or_high")
    width = (hi - lo) / lo if lo and hi and lo > 0 else 0.0
    return tier(day["fill"]) + 0.05 * width


def commission(qty, price):
    if qty <= 0:
        return 0.0
    return round(min(max(0.0035 * qty, 0.35), 0.01 * qty * price), 2)


def size(name, eq, entry, stop):
    if name == "SAFE":
        risk = entry - stop
        if risk <= 0:
            return 0, "stop at or above the real-ish entry"
        q = min(int(eq * 0.02 // risk), int(eq * 0.9 // entry))
        return q, None if q >= 1 else "2% rule: one share risks more than 2% at the real-ish entry"
    if name == "ALL-IN":
        q = int((eq - 2.0) // entry)
        return q, None if q >= 1 else "cannot afford one share"
    lev = 2.0 if eq >= MARGIN_MIN else 1.0
    q = int(eq * lev // entry)
    return q, None if q >= 1 else "cannot afford one share"


def replay(name, sim_days):
    eq = START - FX_FEE
    days = []
    for d in sim_days:
        if not d.get("symbol"):
            days.append({"date": d["date"], "symbol": None, "pnl": 0.0, "equity": round(eq, 2),
                         "how": "no trade"})
            continue
        s = slip(d)
        entry = round(d["fill"] * (1 + s), 2)
        how = d.get("exit_how", "")
        base_exit = d["exit"]
        if how == "target":
            ex = d["target"]
        elif how == "gapped through the target":
            ex = base_exit
        elif how == "stop":
            ex = min(base_exit, d["stop"] * (1 - 2 * s))
        elif how == "gapped through the stop":
            ex = base_exit * (1 - 2 * s)
        else:  # flat by 15:55 / last bar: market sell
            ex = base_exit * (1 - s)
        ex = round(ex, 2)
        if name == "RISKDESK":  # the Risk Desk's own stressed 2% sizing, on the real-ish account
            import riskdesk
            qty = riskdesk.size(dict(d, fill=entry), eq)
            why = None if qty >= 1 else "Risk Desk: one share risks more than 2% at the real-ish entry"
        else:
            qty, why = size(name, eq, entry, d["stop"])
        moon = name in ("MOONSHOT", "MULTISHOT", "LIVESHOT")
        lev = 2.0 if (moon and eq >= MARGIN_MIN) else (1.0 if moon else None)
        if qty < 1:
            days.append({"date": d["date"], "symbol": d["symbol"], "qty": 0, "pnl": 0.0,
                         "equity": round(eq, 2), "how": "skipped", "note": why,
                         "sim_qty": d.get("qty"), "sim_pnl": d.get("pnl")})
            continue
        fees = commission(qty, entry) + commission(qty, ex)
        gross = (ex - entry) * qty
        pnl = round(gross - fees, 2)
        pnl = max(pnl, -eq)
        before = eq
        eq = round(eq + pnl, 2)
        days.append({
            "date": d["date"], "symbol": d["symbol"], "qty": qty, "entry": entry, "exit": ex,
            "how": how, "slip_pct": round(s * 100, 3), "fees": round(fees, 2),
            "friction": round((d["fill"] - entry) * qty + (ex - base_exit) * qty - fees, 2)
            if how not in ("target", "gapped through the target") else
            round((d["fill"] - entry) * qty - fees, 2),
            "leverage": lev, "pnl": pnl, "ret_pct": round(pnl / before * 100, 2), "equity": eq,
            "sim_qty": d.get("qty"), "sim_pnl": d.get("pnl"),
            "gap_flag": how.startswith("gapped"),
        })
    return {"start": START, "fx_fee": FX_FEE, "equity": round(eq, 2), "days": days}


def rebuild():
    out = {"model": __doc__.split("    python3")[0].strip(), "portfolios": {}}
    for name, fn in SOURCES:
        path = os.path.join(ROOT, "paper", fn)
        if not os.path.exists(path):
            continue
        with open(path) as f:
            sim = json.load(f)
        rows = sim.get("days", sim.get("trades", []))
        out["portfolios"][name] = dict(replay(name, rows), sim_equity=sim["equity"])
    with open(OUT, "w") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    return out


def summary(out):
    print("SIM vs REAL-ISH (same picks, real-world friction)")
    print("%-9s %10s %10s %10s %8s %10s %6s" % ("account", "sim", "real-ish", "gap", "fees", "friction", "skips"))
    for name, p in out["portfolios"].items():
        traded = [d for d in p["days"] if d.get("qty")]
        fees = sum(d["fees"] for d in traded)
        fr = sum(d["friction"] for d in traded)
        skips = sum(1 for d in p["days"] if d.get("how") == "skipped")
        print("%-9s %10.2f %10.2f %+10.2f %8.2f %10.2f %6d" % (
            name, p["sim_equity"], p["equity"], p["equity"] - p["sim_equity"], fees, fr, skips))


if __name__ == "__main__":
    summary(rebuild())
