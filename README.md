# tradepilot
## Auto Mode (fully automatic PAPER trading)

Auto mode scans 50 liquid NSE stocks during market hours — 17 symbols
every 60s in rotating batches, so the full universe is covered every
~3 minutes without increasing the Groww request rate — and trades the
paper account by itself using the playbook strategies:
ORB + VWAP filter (main), VWAP first pullback, CPR bias filter.
After a Groww 429 rate limit, Groww is skipped for 5 minutes (Yahoo
fallback) instead of being hammered.

**PAPER ONLY.** The auto engine never places real Groww orders; real
order endpoints (`/bridge/orders`) stay confirmation-gated.

Rules: ₹10,000 paper capital, max ₹100 risk/trade, max 2 trades/day,
daily stop −₹200, entries 09:30–14:30 IST, square-off 15:15 IST,
target 2R, stop-loss + time exit, slippage (0.05%/side) and estimated
charges deducted. Long-only v1.

Control (all require `Authorization: Bearer <MUSE_BRIDGE_TOKEN>`):

- `POST /auto/start` — switch auto mode ON (survives restarts)
- `POST /auto/stop` — kill switch: no new entries; open paper
  positions still get stop/target/square-off exits
- `GET /auto/status` — enabled, config, today's trades/P&L, positions,
  last scan + reason if idle
- `GET /auto/trades` — journal (entry/exit/reason/charges/net/R)

Default is OFF after deploy. Set env `AUTO_MODE=true` to auto-start on
boot. Optional env: `AUTO_UNIVERSE` (comma symbols), `AUTO_CAPITAL`,
`AUTO_MAX_RISK`, `AUTO_DAILY_LOSS_LIMIT`.

Market data: Groww candles primary (key needs daily approval in the
Groww app), Yahoo Finance fallback; stale data (>25 min) is not traded.

Tests: `python -m pytest test_auto_engine.py -q`

## US Auto Mode (second setup, PAPER ONLY)

Separate $10,000 US paper account (NSE ₹ account untouched). Scans 21
liquid US large caps (AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO AMD
NFLX JPM V MA UNH XOM COST PG HD BAC CRM ORCL) — 7 symbols every 60s
rotating, full universe every ~3 min. Data: Yahoo Finance chart API
5m candles, stale (>25 min) data not traded. No broker, no real orders.

Session 09:30–16:00 ET = 20:00–02:30 IST (winter) / 19:00–01:30 IST
(summer, DST automatic). Entries 09:45–12:00 and 15:00–15:30 ET
(20:15–22:30 and 01:30–02:00 IST winter), square-off 15:55 ET.
Strategies: ORB (09:30–09:45 ET) + VWAP, VWAP first pullback, CPR
bias. Rules: max $10 risk/trade, max 2 trades/day, daily stop −$20,
1 open position, target 2R, slippage + estimated US fees. Long-only.

Enabled by default (idles outside US hours, scans from the open);
kill switch state survives restarts. Control (bridge token required):
`POST /us-auto/start`, `POST /us-auto/stop`, `GET /us-auto/status`,
`GET /us-auto/trades`. Dashboard at `/` shows both engines.

Tests: `python -m pytest test_us_auto_engine.py -q`
