#!/usr/bin/env python3
"""Write the dashboard's "Live: what's happening" files.

    python3 paper/export_live.py OUT_DIR   # -> OUT_DIR/live_now.json, OUT_DIR/live_feed.json

live_now:  one row per account right now: holding / flat / done for the day, the open
           trade with its live price (Finnhub, else Yahoo), open P&L and room to the stop.
live_feed: today's buys and sells across every account, newest first.
Simulated accounts only; nothing here talks to a broker.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper  # noqa: E402

BOOKS = (("SAFE", "ledger.json", "days"), ("ALL-IN", "ledger_allin.json", "days"),
         ("MOONSHOT", "ledger_moon.json", "days"), ("MULTISHOT", "ledger_multi.json", "trades"),
         ("LIVESHOT", "ledger_live.json", "trades"),
         ("RISKDESK", "ledger_risk.json", "trades"))


def load(fn):
    path = os.path.join(paper.ROOT, "paper", fn)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def main(out_dir):
    now = paper.now_ny()
    today = now.strftime("%Y-%m-%d")
    hm = now.strftime("%H:%M")
    market = now.weekday() < 5 and "09:30" <= hm < "16:00"
    rows, feed, prices = [], [], {}
    for name, fn, key in BOOKS:
        led = load(fn)
        if led is None:
            led = {"equity": paper.START, "open": None, key: []}
        done = [d for d in led[key] if d.get("date") == today]
        traded = [d for d in done if d.get("symbol")]
        realized = round(sum(d["pnl"] for d in traded), 2)
        pos = led.get("open")
        r = {"portfolio": name, "status": "flat", "symbol": "", "qty": 0, "fill": None,
             "fill_time": "", "stop": None, "target": None, "price": None, "open_pnl": 0.0,
             "open_pct": 0.0, "to_stop_pct": None, "equity": round(led["equity"], 2),
             "live_equity": round(led["equity"], 2), "trades_today": len(traded),
             "realized_today": realized, "where": "your Mac" if name == "LIVESHOT" else "cloud",
             "as_of": now.strftime("%a %b %-d, %-I:%M %p ET"), "market": "open" if market else "closed"}
        if pos and pos.get("date") == today:
            sym = pos["symbol"]
            if sym not in prices:
                try:
                    prices[sym] = paper.chart(sym)[0]
                except Exception:  # noqa: BLE001
                    prices[sym] = None
            px = prices[sym]
            r.update(status="holding", symbol=sym, qty=pos["qty"], fill=pos["fill"],
                     fill_time=pos.get("fill_time", ""), stop=pos["stop"], target=pos.get("target"))
            if px:
                pnl = round((px - pos["fill"]) * pos["qty"], 2)
                r.update(price=round(px, 2), open_pnl=pnl,
                         open_pct=round(pnl / led["equity"] * 100, 2) if led["equity"] else 0.0,
                         to_stop_pct=round((px - pos["stop"]) / px * 100, 2),
                         live_equity=round(led["equity"] + pnl, 2))
            feed.append({"time": pos.get("fill_time", ""), "portfolio": name, "kind": "buy", "symbol": sym,
                         "text": "bought %d %s @ $%.2f, stop $%.2f%s" % (
                             pos["qty"], sym, pos["fill"], pos["stop"],
                             ", target $%.2f" % pos["target"] if pos.get("target") else ", no target"),
                         "pnl": None})
        elif traded and (name in ("SAFE", "ALL-IN", "MOONSHOT") or hm >= "15:00"):
            r["status"] = "done"
        if name == "LIVESHOT" and not traded and not pos:
            r["status"] = "on your Mac" if market else "flat"
        for d in traded:
            feed.append({"time": d.get("fill_time", ""), "portfolio": name, "kind": "buy", "symbol": d["symbol"],
                         "text": "bought %d %s @ $%.2f" % (d["qty"], d["symbol"], d["fill"]), "pnl": None})
            feed.append({"time": d.get("exit_time", ""), "portfolio": name, "kind": "sell", "symbol": d["symbol"],
                         "text": "sold %d %s @ $%.2f (%s)" % (d["qty"], d["symbol"], d["exit"], d.get("exit_how", "")),
                         "pnl": d["pnl"]})
        rows.append(r)
    feed.sort(key=lambda e: (e["time"], e["kind"] == "buy"), reverse=True)
    meta = [{"label": "As of", "value": now.strftime("%a %b %d, %H:%M ET")},
            {"label": "Market", "value": "open" if market else "closed"},
            {"label": "Prices", "value": "Finnhub live quote, Yahoo if Finnhub has none; simulated accounts, no broker"},
            {"label": "LIVESHOT", "value": "runs on your Mac and reports at the close"}]
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "live_now.json"), "w") as f:
        json.dump({"rows": rows, "meta": meta}, f, indent=1)
    with open(os.path.join(out_dir, "live_feed.json"), "w") as f:
        json.dump({"rows": feed, "meta": meta[:1]}, f, indent=1)
    print("live: %d accounts, %d events, as of %s ET" % (len(rows), len(feed), hm))
    for r in rows:
        print("  %-9s %-12s %-5s %s" % (r["portfolio"], r["status"], r["symbol"],
                                        "" if r["price"] is None else "now %.2f open P&L %+.2f" % (r["price"], r["open_pnl"])))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
