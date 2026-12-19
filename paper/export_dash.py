#!/usr/bin/env python3
"""Write the Paper Trading Desk dashboard's two data files.

    python3 paper/export_dash.py OUT_DIR    # -> OUT_DIR/live_days.json, OUT_DIR/realish_days.json

live_days: one row per trading day per account (SAFE, ALL-IN, MOONSHOT, MULTISHOT, LIVESHOT, RISKDESK).
risk_stamps: the Risk Desk's PASS/REJECT stamp and process grade for every closed trade.
MULTISHOT can trade several times a day, so its trades are rolled up into one
row per day (symbols joined with "+", P&L summed, account at the day's end).
realish_days: one row per trade from paper/ledger_real.json.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda fn: os.path.join(ROOT, "paper", fn)  # noqa: E731


def row(name, d):
    return {"date": d["date"], "portfolio": name, "symbol": d.get("symbol") or "",
            "qty": d.get("qty", 0), "fill": d.get("fill"), "exit": d.get("exit"),
            "stop": d.get("stop"), "target": d.get("target"), "or_high": d.get("or_high"),
            "or_low": d.get("or_low"), "fill_time": d.get("fill_time", ""),
            "exit_time": d.get("exit_time", ""), "how": d.get("exit_how", "no trade"),
            "pnl": d["pnl"], "ret_pct": d.get("ret_pct", 0.0), "equity": d["equity"],
            "max_loss": d.get("max_loss")}


def multishot_days(name="MULTISHOT", fn="ledger_multi.json"):
    path = P(fn)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        m = json.load(f)
    out, by_day = [], {}
    for t in m["trades"]:
        by_day.setdefault(t["date"], []).append(t)
    for day in sorted(by_day):
        ts = by_day[day]
        pnl = round(sum(t["pnl"] for t in ts), 2)
        end = ts[-1]["equity"]
        start = end - pnl
        first, last = ts[0], ts[-1]
        r = row(name, dict(first, exit=last["exit"], exit_time=last["exit_time"],
                                  pnl=pnl, equity=end,
                                  ret_pct=round(pnl / start * 100, 2) if start else 0.0))
        r["symbol"] = "+".join(t["symbol"] for t in ts)
        r["qty"] = sum(t["qty"] for t in ts)
        r["how"] = "%d trade%s" % (len(ts), "" if len(ts) == 1 else "s")
        out.append(r)
    return out


def main(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    rows = []
    for name, fn in (("SAFE", "ledger.json"), ("ALL-IN", "ledger_allin.json"), ("MOONSHOT", "ledger_moon.json")):
        with open(P(fn)) as f:
            rows += [row(name, d) for d in json.load(f)["days"]]
    rows += multishot_days()
    rows += multishot_days("LIVESHOT", "ledger_live.json")
    rows += multishot_days("RISKDESK", "ledger_risk.json")
    meta = [{"label": "Source", "value": "paper/ledger.json (SAFE), ledger_allin.json (ALL-IN), ledger_moon.json "
             "(MOONSHOT), ledger_multi.json (MULTISHOT), ledger_live.json (LIVESHOT) and ledger_risk.json (RISKDESK), the last three rolled up per day; repo TradingTest, branch claude/great-fermat-8g0w7r"},
            {"label": "Made by", "value": "python3 paper/export_dash.py after each settle; simulated fills, no broker"}]
    with open(os.path.join(out_dir, "live_days.json"), "w") as f:
        json.dump({"rows": rows, "meta": meta}, f, indent=1)
    with open(P("ledger_real.json")) as f:
        real = json.load(f)["portfolios"]
    rrows = []
    for name, p in real.items():
        for d in p["days"]:
            rrows.append({"date": d["date"], "portfolio": name, "symbol": d.get("symbol") or "",
                          "qty": d.get("qty", 0), "entry": d.get("entry"), "exit": d.get("exit"),
                          "how": d.get("how"), "fees": d.get("fees", 0.0), "slip_pct": d.get("slip_pct"),
                          "pnl": d["pnl"], "equity": d["equity"], "sim_pnl": d.get("sim_pnl") or 0.0,
                          "note": d.get("note", "")})
    rmeta = [{"label": "Source", "value": "paper/ledger_real.json, built by python3 paper/friction.py from the sim ledgers"},
             {"label": "Model", "value": "$2 one-time FX; spread slippage by price tier + 5% of opening-range width (2x on stop "
              "exits, none on target fills); IBKR Tiered-style fees $0.0035/share, $0.35 min, 1% max per order; "
              "MOONSHOT/MULTISHOT 2x margin only at $2,000+; re-sized on the real-ish account"}]
    with open(os.path.join(out_dir, "realish_days.json"), "w") as f:
        json.dump({"rows": rrows, "meta": rmeta}, f, indent=1)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import riskdesk
    j = riskdesk.stamp_all()
    smeta = [{"label": "Source", "value": "paper/risk_journal.json, built by python3 paper/riskdesk.py stamp-all"},
             {"label": "Limits", "value": "%s: stressed risk <= 2%% of the account, cash under $2,000 (2x above), "
              "entry <= 3%% over the range high, -4%% daily loss stop, no repeat symbol, one position" % j["limits"]},
             {"label": "Modeled on", "value": "the hypergrok trading desk's Risk Manager (MIT); stamps never block a trade"}]
    with open(os.path.join(out_dir, "risk_stamps.json"), "w") as f:
        json.dump({"rows": j["rows"], "meta": smeta}, f, indent=1)
    print("wrote %d live rows, %d real-ish rows to %s" % (len(rows), len(rrows), out_dir))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
