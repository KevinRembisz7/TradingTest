#!/usr/bin/env python3
"""LIVESHOT: MULTISHOT's rules on a live Finnhub stream. Runs on your own computer.

Same trade rules as MOONSHOT / MULTISHOT: buy the opening-range breakout with the
widest range %, 2x simulated margin, stop at the bottom of the opening range, no
target, flat by 15:55 ET, up to MAX_TRADES a day, one position at a time, no new
entries after 15:00. The difference is the clock:

  * every trade print for the held stock arrives over Finnhub's WebSocket, so a
    stop is caught within about a second and filled at the price that broke it;
  * the scanner re-runs every SCAN_EVERY minutes in the background, and the best
    candidates are streamed too, so after a stop-out the next trade can start at
    once instead of waiting for the next hourly check.

Its own account: paper/ledger_live.json (start $500). Simulated only: it never
talks to a broker and never places a real order.

Setup on your computer (once):
    git clone <your TradingTest repo> && cd TradingTest
    git checkout claude/great-fermat-8g0w7r
    pip install websocket-client tzdata
    set the FINNHUB_KEY environment variable to your Finnhub key (never commit it)

Each trading day, start it any time before 9:45 ET and leave it running:
    python3 paper/stream.py run            # runs until 16:00 ET, then stops
    python3 paper/stream.py run --push     # ...and pushes ledger_live.json after every buy and sell
    python3 paper/stream.py check          # test the key, the stream and the scanner
    python3 paper/stream.py report
"""
import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper  # noqa: E402

LEDGER = os.path.join(paper.ROOT, "paper", "ledger_live.json")
LEVERAGE = 2.0
MAX_TRADES = 6
FIRST_ENTRY = "09:50"   # first 5-minute bar after the 9:30-9:45 opening range has closed
LAST_ENTRY = "15:00"
FLAT_AT = "15:55"
SCAN_EVERY = 5          # minutes between scanner runs
CANDIDATES = 15         # how many breakouts to stream besides the open trade
FRESH = 60              # seconds a streamed price counts as live


def key():
    return os.environ.get("FINNHUB_KEY", "").strip()


def load():
    if os.path.exists(LEDGER):
        with open(LEDGER) as f:
            return json.load(f)
    return {"start": paper.START, "equity": paper.START, "open": None, "trades": []}


def save(m):
    with open(LEDGER, "w") as f:
        json.dump(m, f, indent=2)
        f.write("\n")


def hm(t):
    return t.strftime("%H:%M")


def log(msg):
    print("[%s ET] %s" % (paper.now_ny().strftime("%H:%M:%S"), msg), flush=True)


class Desk:
    def __init__(self):
        self.lock = threading.Lock()
        self.m = load()
        self.last = {}          # symbol -> (price, unix time)
        self.cands = []         # scanner hits, widest range first
        self.subs = set()
        self.ws = None
        self.scanning = False
        self.last_scan = 0.0
        self.connected = threading.Event()
        self.push = False       # --push: also sync the ledger to GitHub after every buy and sell

    def sync(self, what):
        if self.push:
            threading.Thread(target=push, args=(what,), daemon=True).start()

    # ------------------------------------------------------------ stream
    def on_open(self, ws):
        self.connected.set()
        with self.lock:
            want, self.subs = set(self.subs), set()
        self.subscribe(want)
        log("stream connected")

    def on_message(self, ws, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if msg.get("type") != "trade":
            return
        for tr in msg.get("data") or []:
            sym, px, ts = tr.get("s"), tr.get("p"), (tr.get("t") or 0) / 1000.0
            if not sym or not px:
                continue
            with self.lock:
                self.last[sym] = (px, ts or time.time())
                pos = self.m["open"]
                if pos and pos["symbol"] == sym and px <= pos["stop"]:
                    self.close(round(px - paper.SLIP, 2),
                               "stop" if px >= pos["stop"] - 0.05 else "gapped through the stop")

    def on_close(self, ws, *a):
        self.connected.clear()
        log("stream closed")

    def on_error(self, ws, err):
        log("stream error: %s" % err)

    def subscribe(self, symbols):
        with self.lock:
            add, drop = set(symbols) - self.subs, self.subs - set(symbols)
            self.subs = set(symbols)
        if not self.connected.is_set() or not self.ws:
            return
        for s in add:
            self.ws.send(json.dumps({"type": "subscribe", "symbol": s}))
        for s in drop:
            self.ws.send(json.dumps({"type": "unsubscribe", "symbol": s}))

    def stream_forever(self):
        import websocket
        while True:
            self.ws = websocket.WebSocketApp(
                "wss://ws.finnhub.io?token=" + key(),
                on_open=self.on_open, on_message=self.on_message,
                on_close=self.on_close, on_error=self.on_error)
            self.ws.run_forever(ping_interval=30, ping_timeout=10)
            time.sleep(5)  # dropped: reconnect

    # ------------------------------------------------------------ trading
    def price(self, sym):
        px, ts = self.last.get(sym, (None, 0))
        if px and time.time() - ts <= FRESH:
            return px
        return paper.finnhub_price(sym)

    def close(self, exit_px, how):
        """Caller holds the lock."""
        m, pos = self.m, self.m["open"]
        pnl = round((exit_px - pos["fill"]) * pos["qty"], 2)
        before = m["equity"]
        pnl = max(pnl, -before)
        m["equity"] = round(before + pnl, 2)
        m["trades"].append(dict(pos, exit=exit_px, exit_how=how, exit_time=hm(paper.now_ny()),
                                pnl=pnl, ret_pct=round(pnl / before * 100, 2), equity=m["equity"]))
        m["open"] = None
        save(m)
        self.sync("sold " + pos["symbol"])
        log("LIVESHOT CLOSED %s: %d @ %.2f -> %.2f (%s) P&L $%+.2f, account $%.2f"
            % (pos["symbol"], pos["qty"], pos["fill"], exit_px, how, pnl, m["equity"]))

    def scan(self):
        self.scanning = True
        try:
            code, out = paper.tool("trader-scanner/scan.py", "orb", "--min-price", "5", "--quiet")
            if code != 0:
                log("scan: " + (out.strip().splitlines()[0] if out.strip() else "nothing found"))
                hits = []
            else:
                with open(os.path.join(paper.TR, "watchlist.json")) as f:
                    hits = json.load(f)["hits"]
            hits.sort(key=lambda h: (h["or_high"] - h["or_low"]) / h["or_low"], reverse=True)
            with self.lock:
                self.cands = hits
                pos = self.m["open"]
            want = [h["symbol"] for h in hits[:CANDIDATES]]
            if pos:
                want.append(pos["symbol"])
            self.subscribe(want)
            log("scan: %d breakouts, streaming %d" % (len(hits), len(set(want))))
        except Exception as e:  # noqa: BLE001
            log("scan failed: %s" % e)
        finally:
            self.last_scan = time.time()
            self.scanning = False

    def try_entry(self, now):
        today = now.strftime("%Y-%m-%d")
        with self.lock:
            m = self.m
            if m["open"] or m["equity"] <= 0:
                return
            done = [t for t in m["trades"] if t["date"] == today]
            if len(done) >= MAX_TRADES or not (FIRST_ENTRY <= hm(now) < LAST_ENTRY):
                return
            taken = {t["symbol"] for t in done}
            cands = [h for h in self.cands if h["symbol"] not in taken][:CANDIDATES]
        for h in cands:
            live = self.price(h["symbol"])
            if not live or live <= h["or_high"]:
                continue
            fill = round(live + paper.SLIP, 2)
            stop = int((h["or_low"] - 0.01) * 100) / 100.0
            with self.lock:
                if self.m["open"]:
                    return
                qty = int(self.m["equity"] * LEVERAGE // fill)
                if qty < 1 or stop >= fill:
                    continue
                self.m["open"] = {
                    "date": today, "symbol": h["symbol"], "qty": qty, "fill": fill,
                    "fill_time": hm(now), "stop": stop, "target": None,
                    "max_loss": round((fill - stop) * qty, 2), "or_high": h["or_high"],
                    "or_low": h["or_low"], "leverage": LEVERAGE, "trade_no": len(done) + 1,
                    "range_pct": round((h["or_high"] - h["or_low"]) / h["or_low"] * 100, 2),
                    "source": "stream" if h["symbol"] in self.last else "quote"}
                save(self.m)
                p = self.m["open"]
                self.sync("bought " + p["symbol"])
            self.subscribe([c["symbol"] for c in cands] + [p["symbol"]])
            log("LIVESHOT BUY #%d: %d %s @ %.2f ($%.2f on 2x) | range %.1f%% | stop %.2f | max loss $%.2f"
                % (p["trade_no"], qty, p["symbol"], fill, qty * fill, p["range_pct"], stop, p["max_loss"]))
            return

    def flatten(self, how="flat by 15:55"):
        with self.lock:
            pos = self.m["open"]
        if not pos:
            return
        px = self.price(pos["symbol"])
        if not px:
            px, _ = paper.chart(pos["symbol"])
        with self.lock:
            if self.m["open"]:
                self.close(round(px - paper.SLIP, 2), how)


def leftover(desk):
    """An open trade from an earlier day (the script was stopped): settle it on bars."""
    pos = desk.m["open"]
    if pos and pos["date"] != paper.now_ny().strftime("%Y-%m-%d"):
        res = paper.simulate(pos)
        if res:
            exit_px, how, _ = res
            with desk.lock:
                desk.close(exit_px, how + " (replayed)")


def wait_for_session():
    """Started after the close or on a weekend: sleep until 9:30 ET on the next weekday."""
    from datetime import timedelta
    now = paper.now_ny()
    day = now
    if hm(now) >= FLAT_AT or now.weekday() >= 5:
        day = now + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    start = day.replace(hour=9, minute=30, second=0, microsecond=0)
    if start > now:
        log("market closed. Sleeping until %s ET (keep the Mac awake)." % start.strftime("%a %b %d %H:%M"))
        while paper.now_ny() < start:
            time.sleep(30)


PUSH_LOCK = threading.Lock()


def push(what="end of day"):
    """Commit and push paper/ledger_live.json (one push at a time)."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")  # never hang on a password prompt

    def git(*a):
        return subprocess.run(["git", *a], cwd=paper.ROOT, capture_output=True, text=True, env=env)
    with PUSH_LOCK:
        git("add", "paper/ledger_live.json")
        if git("diff", "--cached", "--quiet").returncode == 0:
            return log("push: nothing new")
        git("commit", "-m", "LIVESHOT %s (%s)" % (what, paper.now_ny().strftime("%Y-%m-%d %H:%M")))
        git("pull", "--rebase", "--autostash")
        r = git("push")
        log("push (%s): %s" % (what, "done" if r.returncode == 0 else r.stderr.strip()[:200]))

def run(do_push=False):
    if not key():
        print("Set FINNHUB_KEY first (your Finnhub API key). See the top of this file.")
        return 1
    if not os.path.exists(os.path.join(paper.TR, "universe.txt")):
        os.makedirs(paper.TR, exist_ok=True)
        log("building the stock universe (first run only)...")
        code, out = paper.tool("trader-scanner/scan.py", "universe")
        if code != 0:
            log("universe build FAILED: " + out.strip()[-300:])
            return 1
    wait_for_session()
    desk = Desk()
    desk.push = do_push
    leftover(desk)
    if desk.m["open"]:
        desk.subs.add(desk.m["open"]["symbol"])
    desk.sync("started")  # with --push: show the current position on the dashboard right away
    threading.Thread(target=desk.stream_forever, daemon=True).start()
    log("LIVESHOT on. Account $%.2f. Waiting for %s ET to trade." % (desk.m["equity"], FIRST_ENTRY))
    while True:
        now = paper.now_ny()
        t = hm(now)
        if t >= FLAT_AT:
            desk.flatten()
            break
        if t >= FIRST_ENTRY:
            if not desk.scanning and time.time() - desk.last_scan >= SCAN_EVERY * 60:
                threading.Thread(target=desk.scan, daemon=True).start()
            desk.try_entry(now)
        time.sleep(1)
    report()
    if do_push:
        push()
    return 0


def check():
    ok = True
    print("FINNHUB_KEY set:", bool(key())); ok &= bool(key())
    q = None
    try:
        import urllib.request
        req = urllib.request.Request("https://finnhub.io/api/v1/quote?symbol=AAPL",
                                     headers={"X-Finnhub-Token": key()})
        with urllib.request.urlopen(req, timeout=10) as r:
            q = json.load(r)
    except Exception as e:  # noqa: BLE001
        print("quote: FAILED", e)
    print("quote AAPL:", q and q.get("c")); ok &= bool(q and q.get("c"))
    try:
        import websocket
        ws = websocket.create_connection("wss://ws.finnhub.io?token=" + key(), timeout=10)
        ws.send(json.dumps({"type": "subscribe", "symbol": "AAPL"}))
        ws.settimeout(8)
        try:
            print("stream: connected, first message:", ws.recv()[:120])
        except Exception:  # noqa: BLE001
            print("stream: connected (no trades in 8s; normal outside market hours)")
        ws.close()
    except Exception as e:  # noqa: BLE001
        print("stream: FAILED", e); ok = False
    uni = os.path.join(paper.TR, "universe.txt")
    if not os.path.exists(uni):
        os.makedirs(paper.TR, exist_ok=True)
        code, out = paper.tool("trader-scanner/scan.py", "universe")
        if code != 0:
            print("universe: FAILED", out.strip()[-300:]); ok = False
    if os.path.exists(uni):
        with open(uni) as f:
            print("universe: %d stocks" % sum(1 for _ in f))
    print("ALL GOOD" if ok else "fix the FAILED lines above")
    return 0 if ok else 1


def report():
    m = load()
    print("== LIVESHOT (MULTISHOT rules on a live stream, your computer)")
    print("Paper account, start $%.2f, now $%.2f (%+.2f%% total)"
          % (m["start"], m["equity"], (m["equity"] / m["start"] - 1) * 100))
    for t in m["trades"][-12:]:
        print("%-10s #%s %-6s %5d %9.2f %9.2f  %s-%s %-20s %+9.2f %10.2f" % (
            t["date"], t.get("trade_no", "?"), t["symbol"], t["qty"], t["fill"], t["exit"],
            t["fill_time"], t["exit_time"], t["exit_how"][:20], t["pnl"], t["equity"]))
    if m["open"]:
        p = m["open"]
        print("OPEN: %d %s @ %.2f, stop %.2f" % (p["qty"], p["symbol"], p["fill"], p["stop"]))
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "run":
        sys.exit(run("--push" in sys.argv))
    sys.exit({"check": check, "report": report}[cmd]())
