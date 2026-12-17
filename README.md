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
