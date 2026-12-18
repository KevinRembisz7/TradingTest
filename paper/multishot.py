#!/usr/bin/env python3
"""MULTISHOT: MOONSHOT's risk rules, but it checks the market all day and takes
several trades.

Same as MOONSHOT for each trade: the breakout with the widest opening range %,
2x simulated margin, stop at the bottom of the opening range, no target, out by
15:55. The difference is the clock: `tick` runs every hour at :37 from 10:37 to
15:37 ET (hourly is the scheduler's limit). Each tick it
  1. walks the open trade (if any) through the 5-minute bars that finished since
     the entry and closes it if the stop was hit,
  2. if flat, before 15:00 and under MAX_TRADES today, scans again and buys the
     wildest breakout that is still above its range and not traded yet today.
`settle` (run by paper.py settle after the close) flattens anything left at 15:55.
One position at a time. Simulated only: no broker, no real orders.

    python3 paper/multishot.py tick
    python3 paper/multishot.py settle
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper  # noqa: E402

LEDGER = os.path.join(paper.ROOT, "paper", "ledger_multi.json")
LEVERAGE = 2.0
MAX_TRADES = 6
LAST_ENTRY = "15:00"


def load():
    if os.path.exists(LEDGER):
        with open(LEDGER) as f:
            return json.load(f)
    return {"start": paper.START, "equity": paper.START, "open": None, "trades": []}


def save(m):
    with open(LEDGER, "w") as f:
        json.dump(m, f, indent=2)
        f.write("\n")


def walk(pos, until_min):
    """Bars that finished by `until_min` (minutes after midnight NY): stop hit?"""
    _, bars = paper.chart(pos["symbol"])
    bars = [b for b in bars if b["t"].strftime("%Y-%m-%d") == pos["date"]]
    hh, mm = map(int, pos["fill_time"].split(":"))
    start_min = (hh * 60 + mm) // 5 * 5
    for b in bars:
        m = b["t"].hour * 60 + b["t"].minute
        if m < start_min or m + 5 > until_min:
            continue
        if m >= 15 * 60 + 55:
            break
        if b["o"] <= pos["stop"]:
            return round(b["o"] - paper.SLIP, 2), "gapped through the stop", b["t"].strftime("%H:%M")
        if b["l"] <= pos["stop"]:
            return round(pos["stop"] - paper.SLIP, 2), "stop", b["t"].strftime("%H:%M")
    return None


def close(m, pos, exit_px, how, when):
    pnl = round((exit_px - pos["fill"]) * pos["qty"], 2)
    before = m["equity"]
    pnl = max(pnl, -before)
    m["equity"] = round(before + pnl, 2)
    m["trades"].append(dict(pos, exit=exit_px, exit_how=how, exit_time=when, pnl=pnl,
                            ret_pct=round(pnl / before * 100, 2), equity=m["equity"]))
    m["open"] = None
    print("MULTISHOT CLOSED %s: %d @ %.2f -> %.2f (%s at %s) P&L $%+.2f, account $%.2f"
          % (pos["symbol"], pos["qty"], pos["fill"], exit_px, how, when, pnl, m["equity"]))


def tick():
    m = load()
    now = paper.now_ny()
    today = now.strftime("%Y-%m-%d")
    now_min = now.hour * 60 + now.minute
    pos = m["open"]
    if pos and pos["date"] != today:  # left over from a missed settle: close at that day's end
        res = paper.simulate(pos)
        if res:
            close(m, pos, *res)
            save(m)
        pos = m["open"]
    if pos:
        res = walk(pos, now_min)
        if res:
            close(m, pos, *res)
            save(m)
        else:
            print("MULTISHOT holding %d %s @ %.2f (stop %.2f), still open at %s"
                  % (pos["qty"], pos["symbol"], pos["fill"], pos["stop"], now.strftime("%H:%M")))
            return 0
    done_today = [t for t in m["trades"] if t["date"] == today]
    if now.strftime("%H:%M") >= LAST_ENTRY:
        print("MULTISHOT: past %s, no new entries. Trades today: %d." % (LAST_ENTRY, len(done_today)))
        return 0
    if len(done_today) >= MAX_TRADES:
        print("MULTISHOT: %d trades today, the daily maximum." % len(done_today))
        return 0
    if m["equity"] <= 0:
        print("MULTISHOT is busted (account at $0).")
        return 0
    code, out = paper.tool("trader-scanner/scan.py", "orb", "--min-price", "5", "--quiet")
    if code != 0:
        print("MULTISHOT: " + (out.strip().splitlines()[0] if out.strip() else "scanner found nothing"))
        return 0
    with open(os.path.join(paper.TR, "watchlist.json")) as f:
        hits = json.load(f)["hits"]
    taken = {t["symbol"] for t in done_today}
    ranked = sorted((h for h in hits if h["symbol"] not in taken),
                    key=lambda h: (h["or_high"] - h["or_low"]) / h["or_low"], reverse=True)
    for h in ranked[:15]:
        try:
            live, _ = paper.chart(h["symbol"])
        except Exception:  # noqa: BLE001
            continue
        time.sleep(0.3)
        if not live or live <= h["or_high"]:
            continue
        fill = round(live + paper.SLIP, 2)
        stop = int((h["or_low"] - 0.01) * 100) / 100.0
        qty = int(m["equity"] * LEVERAGE // fill)
        if qty < 1 or stop >= fill:
            continue
        t = paper.now_ny()
        m["open"] = {"date": today, "symbol": h["symbol"], "qty": qty, "fill": fill,
                     "fill_time": t.strftime("%H:%M"), "stop": stop, "target": None,
                     "max_loss": round((fill - stop) * qty, 2), "or_high": h["or_high"],
                     "or_low": h["or_low"], "leverage": LEVERAGE, "trade_no": len(done_today) + 1,
                     "range_pct": round((h["or_high"] - h["or_low"]) / h["or_low"] * 100, 2)}
        save(m)
        print("MULTISHOT BUY #%d: %d %s @ %.2f ($%.2f on 2x) | range %.1f%% | stop %.2f | max loss $%.2f"
              % (len(done_today) + 1, qty, h["symbol"], fill, qty * fill,
                 m["open"]["range_pct"], stop, m["open"]["max_loss"]))
        return 0
    print("MULTISHOT: no fresh breakout still above its range.")
    return 0


def settle():
    m = load()
    pos = m["open"]
    if not pos:
        return 0
    res = paper.simulate(pos)
    if res is None:
        print("MULTISHOT: session not finished, try after 4:00 PM ET.")
        return 1
    close(m, pos, *res)
    save(m)
    return 0


def report():
    m = load()
    print("== MULTISHOT (wildest breakout, 2x margin, no target, re-checks every hour)")
    print("Paper account, start $%.2f, now $%.2f (%+.2f%% total)"
          % (m["start"], m["equity"], (m["equity"] / m["start"] - 1) * 100))
    for t in m["trades"][-12:]:
        print("%-10s #%s %-6s %5d %9.2f %9.2f  %-22s %+9.2f %10.2f" % (
            t["date"], t.get("trade_no", "?"), t["symbol"], t["qty"], t["fill"], t["exit"],
            t["exit_how"][:22], t["pnl"], t["equity"]))
    if m["open"]:
        p = m["open"]
        print("OPEN: %d %s @ %.2f, stop %.2f" % (p["qty"], p["symbol"], p["fill"], p["stop"]))
    return 0


if __name__ == "__main__":
    sys.exit({"tick": tick, "settle": settle, "report": report}[sys.argv[1] if len(sys.argv) > 1 else "report"]())
