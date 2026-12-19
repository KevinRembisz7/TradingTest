# Risk limits v1 - 2026-12-19 - set up at the user's request

Change record: user, in chat, 2026-12-19: "Build Risk Desk". The user had also
said "Keep full send": these limits never block SAFE, ALL-IN, MOONSHOT,
MULTISHOT or LIVESHOT. They only stamp those trades (shadow mode), and they do
govern the sixth account, RISKDESK. Change a limit only by telling Claude in
chat; the new version gets a number, a date and the quoted instruction.

Modeled on the Risk Manager in the hypergrok trading desk
(github.com/galleonlabs/hypergrok-trading-desk, MIT), adapted from crypto perps
to US stocks on a small Canadian paper account.

| Limit | Value | Why |
| --- | --- | --- |
| stop | required on every entry, below the entry | the stop defines the size |
| max risk per trade | 2% of the account, at the **stressed** stop | the hypergrok desk's own ceiling |
| stressed stop | stop x (1 - 2 x slippage), plus fees on both legs | a stop is a market exit and fills worse than its trigger |
| leverage | cash (1x) under $2,000; up to 2x at $2,000+ | the usual margin-account minimum |
| chase | entry at most 3% above the opening-range high | buying far past the breakout is buying someone else's exit |
| daily loss stop | -4% of the day's starting account (closed trades) | no new risk for the rest of the day |
| repeat | no second entry in a symbol already traded today | no revenge trades |
| positions | one open position per account | |
| RISKDESK only | at most 3 trades a day, none after 15:00, out by 15:55 | |

Slippage is the friction model's (paper/friction.py): price tier (<$10 0.40%,
<$50 0.15%, <$200 0.05%, else 0.03%) + 5% of the opening-range width. Fees are
IBKR Tiered-style: $0.0035 a share, $0.35 minimum, 1% maximum, per order.

Stress is a sizing assumption, not a maximum loss: a gap or a halt can blow past it.

## Process vs outcome

Every closed trade gets two grades, kept apart:

|                | made money | lost money |
| --- | --- | --- |
| **PASS**   | Earned it | Good bet, bad luck |
| **REJECT** | Got lucky | Paid for it |

The SEATBELT line replays each account's own trades with the Risk Desk in
charge: any trade that fails chase, daily loss or repeat is skipped, and the
rest are re-sized by the stressed 2% rule.

    python3 paper/riskdesk.py report      # stamps, grades, seatbelt vs actual
