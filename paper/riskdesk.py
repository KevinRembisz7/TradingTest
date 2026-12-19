#!/usr/bin/env python3
"""RISK DESK: a risk manager for the paper desk, modeled on the hypergrok
trading desk's Risk Manager (github.com/galleonlabs/hypergrok-trading-desk, MIT).

Two jobs:

1. SHADOW STAMPS (never blocks anything). Every trade any account takes gets a
   stamp:  RISK | <account> <date> <symbol> | PASS | ...   or   REJECT | gate failed: ...
   The full-send accounts still trade exactly as before; the stamp only records
   what a real desk's risk manager would have said, and the journal grades each
   trade on PROCESS (stamp) and OUTCOME (P&L) separately.

2. RISKDESK (account #6). Same scanner and same picks style as MULTISHOT (the
   widest opening-range breakout, stop at the range low, no target, out by
   15:55, checked every hour at :37), but it only takes a trade the Risk Desk
   PASSES, sized from the STRESSED stop (stop slippage + fees), never the bare stop.

The limits (RULES, also written out in paper/RISK_LIMITS.md):
  stop            every entry has a stop below the entry
  risk_per_trade  loss at the stressed stop <= 2% of the account
  leverage        cash (1x) under $2,000; up to 2x only at $2,000+ (margin minimum)
  chase           entry no more than 3% above the opening-range high
  daily_loss      down 4% on the day (closed trades) -> no new risk today
  repeat          no second entry in a symbol already traded today
  positions       one open position per account

Stressed loss at the stop (hypergrok's stressed_distance, with this desk's
friction model from friction.py):
  s          = friction.slip(trade)           price-tier spread + 5% of range width
  stop_fill  = stop x (1 - 2s)                a stop is a market exit in a fast tape
  loss       = qty x (entry - stop_fill) + fees(entry leg) + fees(stop leg)
Stress is a sizing assumption, not a guaranteed maximum loss: a gap can blow past it.

Simulated only: nothing here talks to a broker.

    python3 paper/riskdesk.py stamp-all   # rebuild paper/risk_journal.json from every ledger
    python3 paper/riskdesk.py tick        # hourly: RISKDESK's own trade (cloud trigger)
    python3 paper/riskdesk.py settle      # after the close
    python3 paper/riskdesk.py report
"""
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import friction  # noqa: E402
import paper  # noqa: E402

LEDGER = os.path.join(paper.ROOT, "paper", "ledger_risk.json")
JOURNAL = os.path.join(paper.ROOT, "paper", "risk_journal.json")
LIMITS_VERSION = "v1 2026-12-19"
RULES = {
    "max_risk_pct": 2.0,        # loss at the stressed stop, % of the account
    "margin_min": 2000.0,       # under this: cash only (1x)
    "max_leverage": 2.0,        # at margin_min and above
    "max_chase_pct": 3.0,       # entry above the opening-range high
    "daily_loss_pct": 4.0,      # closed-trade loss on the day that stops new risk
    "max_trades": 3,            # RISKDESK's own daily cap
    "last_entry": "15:00",
}
BOOKS = (("SAFE", "ledger.json", "days"), ("ALL-IN", "ledger_allin.json", "days"),
         ("MOONSHOT", "ledger_moon.json", "days"), ("MULTISHOT", "ledger_multi.json", "trades"),
         ("LIVESHOT", "ledger_live.json", "trades"), ("RISKDESK", "ledger_risk.json", "trades"))


# ---------------------------------------------------------------- the math
def stress(t):
    """(slip fraction, stressed stop fill) for a trade-like dict with fill/stop/or_*."""
    s = friction.slip(t)
    return s, t["stop"] * (1 - 2 * s)


def stressed_loss(t, qty):
    s, stop_fill = stress(t)
    return round(qty * (t["fill"] - stop_fill)
                 + friction.commission(qty, t["fill"]) + friction.commission(qty, stop_fill), 2)


def allowed_leverage(equity):
    return RULES["max_leverage"] if equity >= RULES["margin_min"] else 1.0


def size(t, equity):
    """RISKDESK sizing: whole shares whose stressed loss fits the per-trade budget
    and whose cost fits the cash (or margin, at $2,000+). Rounds down, never up."""
    budget = equity * RULES["max_risk_pct"] / 100
    _, stop_fill = stress(t)
    per = t["fill"] - stop_fill + 2 * 0.0035
    if per <= 0:
        return 0
    q = min(int(budget // per), int(equity * allowed_leverage(equity) // t["fill"]))
    while q > 0 and stressed_loss(t, q) > budget:
        q -= 1
    return max(q, 0)


# ---------------------------------------------------------------- the stamp
def stamp(t, qty, equity, day_pnl=0.0, day_start=None, traded_today=(), is_open=False):
    """Every gate, with its numbers. Returns a dict with verdict PASS/REJECT."""
    day_start = equity if day_start is None else day_start
    gates = []

    def gate(name, ok, detail):
        gates.append({"gate": name, "ok": bool(ok), "detail": detail})

    entry, stop = t["fill"], t.get("stop")
    has_stop = stop is not None and stop < entry
    gate("stop", has_stop, "stop %s vs entry %.2f" % ("none" if stop is None else "%.2f" % stop, entry))
    loss = stressed_loss(t, qty) if has_stop else None
    risk_pct = round(loss / equity * 100, 2) if loss is not None and equity > 0 else None
    gate("risk_per_trade", risk_pct is not None and risk_pct <= RULES["max_risk_pct"],
         "stressed loss $%s = %s%% of $%.2f (max %.1f%%)" % (
             "?" if loss is None else "%.2f" % loss, "?" if risk_pct is None else risk_pct,
             equity, RULES["max_risk_pct"]))
    lev = round(qty * entry / equity, 2) if equity > 0 else 99
    cap = allowed_leverage(equity)
    gate("leverage", lev <= cap + 1e-9, "%.2fx of the account (allowed %.0fx%s)" % (
        lev, cap, "" if cap > 1 else ", cash only under $%d" % RULES["margin_min"]))
    oh = t.get("or_high")
    chase = round((entry / oh - 1) * 100, 2) if oh else None
    gate("chase", chase is not None and chase <= RULES["max_chase_pct"],
         "entry %s%% above the range high %s (max %.0f%%)" % (
             "?" if chase is None else chase, "?" if oh is None else "%.2f" % oh, RULES["max_chase_pct"]))
    dl = round(day_pnl / day_start * 100, 2) if day_start else 0.0
    gate("daily_loss", dl > -RULES["daily_loss_pct"],
         "day so far %+.2f%% (stop at -%.0f%%)" % (dl, RULES["daily_loss_pct"]))
    gate("repeat", t["symbol"] not in traded_today,
         "%s %s today" % (t["symbol"], "already traded" if t["symbol"] in traded_today else "not traded yet"))
    gate("positions", not is_open, "one open position at a time")
    failed = [g for g in gates if not g["ok"]]
    verdict = "PASS" if not failed else "REJECT"
    head = "RISK | %s %s %s | %s" % (t.get("_book", ""), t.get("date", ""), t["symbol"], verdict)
    line = head + (" | %d sh, stressed risk %s%%" % (qty, risk_pct) if not failed
                   else " | gate failed: %s (%s)" % (failed[0]["gate"], failed[0]["detail"]))
    return {"verdict": verdict, "line": line, "gates": gates, "failed": [g["gate"] for g in failed],
            "stressed_loss": loss, "risk_pct": risk_pct, "leverage": lev, "chase_pct": chase,
            "day_pct": dl, "limits": LIMITS_VERSION}


def grade(verdict, pnl):
    """Process (the stamp) vs outcome (the money), kept apart."""
    if verdict == "PASS":
        return "Earned it" if pnl > 0 else "Good bet, bad luck"
    return "Got lucky" if pnl > 0 else "Paid for it"


# ---------------------------------------------------------------- journal
def load(fn, key):
    path = os.path.join(paper.ROOT, "paper", fn)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def stamp_all():
    """Stamp every closed trade in every ledger, after the fact, with the state the
    account was in at the time (equity before the trade, the day's closed P&L so far).
    Also builds the SEATBELT line per account: the same trades, skipping any that
    fail a non-size gate (chase, daily loss, repeat), re-sized by the Risk Desk's
    stressed 2% rule on the seatbelt account's own equity."""
    rows, books = [], {}
    for name, fn, key in BOOKS:
        led = load(fn, key)
        if not led:
            continue
        eq0 = led.get("start", paper.START)
        belt = eq0
        by_day = {}
        seat_curve = []
        for d in led[key]:
            if not d.get("symbol") or d.get("exit") is None:
                continue
            day = by_day.setdefault(d["date"], {"pnl": 0.0, "start": d["equity"] - d["pnl"],
                                                "syms": [], "belt_pnl": 0.0, "belt_start": belt})
            before = d["equity"] - d["pnl"]
            t = dict(d, _book=name)
            st = stamp(t, d["qty"], before, day["pnl"], day["start"], day["syms"])
            # seatbelt: same trade, Risk Desk sizing, on the seatbelt equity
            bq = size(t, belt)
            bst = stamp(t, bq, belt, day["belt_pnl"], day["belt_start"], day["syms"]) if bq else None
            bpnl = 0.0
            if bst and bst["verdict"] == "PASS":
                bpnl = round((d["exit"] - d["fill"]) * bq, 2)
                belt = round(belt + bpnl, 2)
                day["belt_pnl"] += bpnl
            seat_curve.append({"date": d["date"], "equity": belt})
            rows.append({
                "date": d["date"], "portfolio": name, "symbol": d["symbol"], "trade_no": d.get("trade_no", 1),
                "qty": d["qty"], "fill": d["fill"], "stop": d["stop"], "exit": d["exit"],
                "how": d.get("exit_how", ""), "pnl": d["pnl"], "equity_before": round(before, 2),
                "verdict": st["verdict"], "failed": ", ".join(st["failed"]),
                "reason": st["line"].split("| gate failed: ")[-1] if st["failed"] else "all gates passed",
                "line": st["line"], "risk_pct": st["risk_pct"], "stressed_loss": st["stressed_loss"],
                "leverage": st["leverage"], "chase_pct": st["chase_pct"], "grade": grade(st["verdict"], d["pnl"]),
                "belt_qty": bq if bst and bst["verdict"] == "PASS" else 0, "belt_pnl": bpnl,
                "belt_equity": belt,
                "belt_note": ("taken, %d sh" % bq) if bst and bst["verdict"] == "PASS" else
                             ("skipped: %s" % (bst["failed"][0] if bst else "1 share already over 2%")),
            })
            day["pnl"] += d["pnl"]
            day["syms"].append(d["symbol"])
        mine = [r for r in rows if r["portfolio"] == name]
        if mine:
            books[name] = {"trades": len(mine), "pass": sum(r["verdict"] == "PASS" for r in mine),
                           "equity": led["equity"], "belt_equity": belt,
                           "rejected_pnl": round(sum(r["pnl"] for r in mine if r["verdict"] == "REJECT"), 2),
                           "passed_pnl": round(sum(r["pnl"] for r in mine if r["verdict"] == "PASS"), 2)}
    out = {"limits": LIMITS_VERSION, "rules": RULES, "rows": rows, "books": books}
    with open(JOURNAL, "w") as f:
        json.dump(out, f, indent=1)
        f.write("\n")
    return out


# ---------------------------------------------------------------- RISKDESK account
def ledger():
    led = load("ledger_risk.json", "trades")
    return led or {"start": paper.START, "equity": paper.START, "open": None, "trades": [],
                   "rejects": []}


def save(m):
    with open(LEDGER, "w") as f:
        json.dump(m, f, indent=2)
        f.write("\n")


def close(m, pos, exit_px, how, when):
    pnl = round((exit_px - pos["fill"]) * pos["qty"], 2)
    before = m["equity"]
    m["equity"] = round(before + pnl, 2)
    m["trades"].append(dict(pos, exit=exit_px, exit_how=how, exit_time=when, pnl=pnl,
                            ret_pct=round(pnl / before * 100, 2), equity=m["equity"]))
    m["open"] = None
    print("RISKDESK CLOSED %s: %d @ %.2f -> %.2f (%s at %s) P&L $%+.2f, account $%.2f"
          % (pos["symbol"], pos["qty"], pos["fill"], exit_px, how, when, pnl, m["equity"]))


def tick():
    import multishot
    m = ledger()
    now = paper.now_ny()
    today = now.strftime("%Y-%m-%d")
    pos = m["open"]
    if pos and pos["date"] != today:
        res = paper.simulate(pos)
        if res:
            close(m, pos, *res)
            save(m)
        pos = m["open"]
    if pos:
        res = multishot.walk(pos, now.hour * 60 + now.minute)
        if res:
            close(m, pos, *res)
            save(m)
        else:
            print("RISKDESK holding %d %s @ %.2f (stop %.2f)" % (pos["qty"], pos["symbol"], pos["fill"], pos["stop"]))
            return 0
    done = [t for t in m["trades"] if t["date"] == today]
    day_pnl = round(sum(t["pnl"] for t in done), 2)
    day_start = m["equity"] - day_pnl
    if now.strftime("%H:%M") >= RULES["last_entry"]:
        print("RISKDESK: past %s, no new entries." % RULES["last_entry"])
        return 0
    if len(done) >= RULES["max_trades"]:
        print("RISKDESK: %d trades today, its daily maximum." % len(done))
        return 0
    if day_pnl / day_start * 100 <= -RULES["daily_loss_pct"]:
        print("RISKDESK: daily loss stop hit (%+.2f%%): no new risk today." % (day_pnl / day_start * 100))
        return 0
    code, out = paper.tool("trader-scanner/scan.py", "orb", "--min-price", "5", "--quiet")
    if code != 0:
        print("RISKDESK: " + (out.strip().splitlines()[0] if out.strip() else "scanner found nothing"))
        return 0
    with open(os.path.join(paper.TR, "watchlist.json")) as f:
        hits = json.load(f)["hits"]
    taken = [t["symbol"] for t in done]
    ranked = sorted(hits, key=lambda h: (h["or_high"] - h["or_low"]) / h["or_low"], reverse=True)
    rejects = []
    for h in ranked[:15]:
        try:
            live, _ = paper.chart(h["symbol"])
        except Exception:  # noqa: BLE001
            continue
        time.sleep(0.3)
        if not live or live <= h["or_high"]:
            continue
        fill = round(live + paper.SLIP, 2)
        t = {"date": today, "symbol": h["symbol"], "fill": fill, "_book": "RISKDESK",
             "stop": int((h["or_low"] - 0.01) * 100) / 100.0, "or_high": h["or_high"], "or_low": h["or_low"]}
        q = size(t, m["equity"])
        if q < 1:
            rejects.append("%s: gate failed: risk_per_trade (1 share already over %.0f%% at the stressed stop)"
                           % (h["symbol"], RULES["max_risk_pct"]))
            continue
        st = stamp(t, q, m["equity"], day_pnl, day_start, taken)
        if st["verdict"] != "PASS":
            rejects.append(st["line"].split("| ", 2)[-1].replace("REJECT | ", h["symbol"] + ": "))
            continue
        tm = paper.now_ny()
        m["open"] = dict(t, qty=q, fill_time=tm.strftime("%H:%M"), target=None,
                         max_loss=st["stressed_loss"], risk_pct=st["risk_pct"], leverage=st["leverage"],
                         trade_no=len(done) + 1, stamp=st["line"],
                         range_pct=round((h["or_high"] - h["or_low"]) / h["or_low"] * 100, 2))
        m["open"].pop("_book", None)
        m.setdefault("rejects", []).append({"date": today, "time": tm.strftime("%H:%M"), "passed_over": rejects})
        save(m)
        print("RISKDESK BUY #%d: %d %s @ %.2f ($%.2f) | stop %.2f | stressed risk $%.2f (%.2f%%)"
              % (len(done) + 1, q, t["symbol"], fill, q * fill, t["stop"], st["stressed_loss"], st["risk_pct"]))
        print("  " + st["line"])
        for r in rejects:
            print("  passed over " + r)
        return 0
    m.setdefault("rejects", []).append({"date": today, "time": now.strftime("%H:%M"), "passed_over": rejects})
    save(m)
    print("RISKDESK: nothing passed the Risk Desk this hour.")
    for r in rejects:
        print("  " + r)
    return 0


def settle():
    m = ledger()
    pos = m["open"]
    if not pos:
        return 0
    res = paper.simulate(pos)
    if res is None:
        print("RISKDESK: session not finished, try after 4:00 PM ET.")
        return 1
    close(m, pos, *res)
    save(m)
    return 0


def report():
    j = stamp_all()
    m = ledger()
    print("== RISKDESK (MULTISHOT's picks, only what the Risk Desk passes, stressed 2% sizing, cash under $2k)")
    print("Paper account, start $%.2f, now $%.2f (%+.2f%% total)"
          % (m["start"], m["equity"], (m["equity"] / m["start"] - 1) * 100))
    for t in m["trades"][-8:]:
        print("%-10s #%s %-6s %5d %9.2f %9.2f  %-22s %+9.2f %10.2f" % (
            t["date"], t.get("trade_no", "?"), t["symbol"], t["qty"], t["fill"], t["exit"],
            t["exit_how"][:22], t["pnl"], t["equity"]))
    if m["open"]:
        p = m["open"]
        print("OPEN: %d %s @ %.2f, stop %.2f" % (p["qty"], p["symbol"], p["fill"], p["stop"]))
    print()
    print("RISK DESK STAMPS (limits %s): would a real desk have signed off?" % LIMITS_VERSION)
    print("%-9s %7s %6s %12s %12s %10s %10s" % ("account", "trades", "PASS", "PASS P&L", "REJECT P&L",
                                               "account", "seatbelt"))
    for name, b in j["books"].items():
        print("%-9s %7d %6d %+12.2f %+12.2f %10.2f %10.2f" % (
            name, b["trades"], b["pass"], b["passed_pnl"], b["rejected_pnl"], b["equity"], b["belt_equity"]))
    last = [r for r in j["rows"] if r["date"] == max((r["date"] for r in j["rows"]), default="")]
    for r in last:
        print("  " + r["line"] + "  -> " + r["grade"])
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "stamp-all":
        j = stamp_all()
        print("stamped %d trades into %s" % (len(j["rows"]), JOURNAL))
        sys.exit(0)
    sys.exit({"tick": tick, "settle": settle, "report": report}[cmd]())
