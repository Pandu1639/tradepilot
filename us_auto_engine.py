"""
TradePilot US AUTO MODE — fully automatic PAPER trading engine (US).

HARD SAFETY: PAPER_ONLY. No broker, no real order code, ever.
Separate US paper account ($10,000) — the NSE rupee account is
untouched. Market data: Yahoo Finance chart API (free, no key),
5-minute candles, with a staleness guard.

Session: NYSE/Nasdaq 09:30-16:00 America/New_York
         = 20:00-02:30 IST in winter (EST), 19:00-01:30 IST in
         summer (EDT). ZoneInfo handles DST automatically.

Strategies (same family as NSE engine):
  1. ORB (first 15 min, 09:30-09:45 ET) + VWAP filter
  2. VWAP first pullback
  3. CPR bias filter (previous US session)
Long-only v1.
"""
import os
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import auto_engine as ae

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

PAPER_ONLY = True
assert PAPER_ONLY, "US auto engine must remain paper-only"


@dataclass
class UsAutoConfig:
    capital: float = 10000.0            # $10,000 separate paper account
    max_risk_per_trade: float = 10.0    # $10 = 0.1% of $10k
    max_trades_per_day: int = 2
    daily_loss_limit: float = 20.0      # stop for day at -$20
    max_open_positions: int = 1
    target_r: float = 2.0
    slippage_pct: float = 0.0005
    orb_min_pct: float = 0.002          # US large caps: range >= 0.2%
    orb_max_pct: float = 0.012
    market_open: dtime = dtime(9, 30)   # ET
    market_close: dtime = dtime(16, 0)  # ET
    # Entry windows ET: first 2.5h after open (from 09:45, after OR)
    # plus last-hour window 15:00-15:30. No entries 12:00-15:00
    # (midday chop) or after 15:30.
    entry_windows: tuple = ((dtime(9, 45), dtime(12, 0)),
                            (dtime(15, 0), dtime(15, 30)))
    square_off: dtime = dtime(15, 55)   # ET, before 16:00 close
    time_exit_minutes: int = 45
    universe: tuple = (
        "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL",
        "META", "TSLA", "AVGO", "AMD", "NFLX",
        "JPM", "V", "MA", "UNH", "XOM",
        "COST", "PG", "HD", "BAC", "CRM",
        "ORCL", "BRK-B", "LLY", "WMT", "ABBV",
        "CVX", "KO", "PEP", "MRK", "CSCO",
        "ACN", "ABT", "MCD", "IBM", "GE",
        "CAT", "GS", "MS", "AXP", "BLK",
        "SCHW", "INTC", "QCOM", "TXN", "AMGN",
        "HON", "UNP", "LOW", "SPGI", "BKNG",
        "ISRG", "ADP", "GILD", "MDLZ", "REGN",
        "VRTX", "LRCX", "ADI", "MU", "PANW",
        "KLAC", "SNPS", "CDNS", "MAR", "CRWD",
        "PYPL", "CSX", "MSI", "PGR", "CB",
        "MMC", "AON", "ETN", "EMR", "ITW",
        "APD", "SHW", "ECL", "FCX", "NEM",
        "DUK", "SO", "NEE", "COP", "EOG",
        "SLB", "MPC", "PSX", "T", "VZ",
        "TMUS", "DIS", "CMCSA", "NKE", "SBUX",
        "TJX", "AMAT", "INTU", "NOW", "UBER",
        "GOOG", "PLTR", "DELL", "SMCI", "ARM",
        "MRVL", "ANET", "FTNT", "DDOG", "WDAY",
        "SHOP", "COIN", "HOOD", "APP", "DASH",
        "ABNB", "WFC", "C", "USB", "PNC",
        "COF", "AIG", "MET", "TRV", "ICE",
        "CME", "MCO", "FIS", "PAYX", "IBKR",
        "DHR", "SYK", "BSX", "MDT", "CI",
        "ELV", "HCA", "BDX", "ZTS", "DXCM",
        "MRNA", "TGT", "ROST", "DLTR", "BBY",
        "EBAY", "LULU", "F", "GM", "AZO",
        "ORLY", "CPRT", "SYY", "KR", "CL",
        "EL", "MNST", "MO", "PM", "YUM",
        "CMG", "HLT", "MGM", "RCL", "EXPE",
        "HAL", "OXY", "VLO", "KMI", "WMB",
        "LIN", "DOW", "NUE", "MMM", "DE",
        "RTX", "LMT", "BA", "URI", "FAST",
        "JCI", "CARR", "EXC", "XEL", "PEG",
        "VST", "CEG", "AMT", "PLD", "EQIX",
        "SPG", "O", "WELL", "PSA", "WBD",
        "EA", "TTWO", "PINS", "ROKU", "RBLX",
    )
    scan_batch_size: int = 34  # 34/min rotating, full 200 every ~6 min

    @classmethod
    def from_env(cls):
        cfg = cls()
        cfg.capital = ae._env_float("US_AUTO_CAPITAL", cfg.capital)
        cfg.max_risk_per_trade = ae._env_float(
            "US_AUTO_MAX_RISK", cfg.max_risk_per_trade)
        cfg.daily_loss_limit = ae._env_float(
            "US_AUTO_DAILY_LOSS_LIMIT", cfg.daily_loss_limit)
        symbols = (os.getenv("US_AUTO_UNIVERSE") or "").strip()
        if symbols:
            cfg.universe = tuple(
                s.strip().upper() for s in symbols.split(",") if s.strip()
            )[:200]
        return cfg


# ---------------------------------------------------------------- session
def now_et():
    return datetime.now(ET)


def is_market_open(now, cfg):
    """now: tz-aware datetime (any zone). Weekday + 09:30-16:00 ET."""
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return False
    return cfg.market_open <= et.time() <= cfg.market_close


def in_entry_window(now, cfg):
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return False
    return any(start <= et.time() <= end
               for start, end in cfg.entry_windows)


def session_ist_label(now, cfg):
    """e.g. '20:00-02:30 IST' for today's ET session (DST-aware)."""
    et = now.astimezone(ET)
    open_et = datetime.combine(et.date(), cfg.market_open, tzinfo=ET)
    close_et = datetime.combine(et.date(), cfg.market_close, tzinfo=ET)
    return (f"{open_et.astimezone(IST):%H:%M}-"
            f"{close_et.astimezone(IST):%H:%M} IST")


def entry_windows_ist_label(now, cfg):
    et = now.astimezone(ET)
    parts = []
    for start, end in cfg.entry_windows:
        s = datetime.combine(et.date(), start, tzinfo=ET)
        e = datetime.combine(et.date(), end, tzinfo=ET)
        parts.append(f"{s.astimezone(IST):%H:%M}-{e.astimezone(IST):%H:%M}")
    return ", ".join(parts) + " IST"


# ---------------------------------------------------------------- yahoo
def parse_yahoo_chart(payload):
    """Parse Yahoo v8 chart payload -> list[ae.Candle] in ET."""
    candles = []
    try:
        result = payload["chart"]["result"][0]
        stamps = result.get("timestamp") or []
        quote = result["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        return candles
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []
    for i, ts in enumerate(stamps):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if None in (o, h, l, c):
                continue
            v = volumes[i] if i < len(volumes) else 0
            candles.append(ae.Candle(
                datetime.fromtimestamp(ts, tz=ET),
                float(o), float(h), float(l), float(c),
                float(v or 0)))
        except (IndexError, TypeError, ValueError):
            continue
    candles.sort(key=lambda x: x.ts)
    return candles


def fetch_yahoo_candles(symbol, interval="5m", range_="2d", session=None):
    """Yahoo Finance chart API, no key. Returns list[ae.Candle] ET."""
    import requests
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval={interval}&range={range_}&includePrePost=false")
    headers = {"User-Agent": "Mozilla/5.0 (TradePilot paper engine)"}
    getter = session.get if session is not None else requests.get
    resp = getter(url, headers=headers, timeout=15)
    resp.raise_for_status()
    return parse_yahoo_chart(resp.json())


def session_candles(candles, now):
    """Candles belonging to the current ET session date, regular hours."""
    et = now.astimezone(ET)
    return [c for c in candles
            if c.ts.astimezone(ET).date() == et.date()
            and dtime(9, 30) <= c.ts.astimezone(ET).time() < dtime(16, 0)]


def completed(candles, now, minutes=5):
    return [c for c in candles
            if c.ts + timedelta(minutes=minutes) <= now]


def prev_session_levels(daily_candles, now):
    et = now.astimezone(ET)
    prev = [c for c in daily_candles
            if c.ts.astimezone(ET).date() < et.date()]
    if not prev:
        return None
    last = prev[-1]
    return ae.cpr(last.high, last.low, last.close)


# ---------------------------------------------------------------- signals
def opening_range(candles):
    """09:30-09:45 ET range from 5-min candles."""
    window = [c for c in candles
              if dtime(9, 30) <= c.ts.astimezone(ET).time() < dtime(9, 45)]
    if len(window) < 2:
        return None
    return max(c.high for c in window), min(c.low for c in window)


def orb_signal(symbol, candles_today, levels, cfg):
    if len(candles_today) < 4:
        return None
    rng = opening_range(candles_today)
    if not rng:
        return None
    orh, orl = rng
    last = candles_today[-1]
    if last.ts.astimezone(ET).time() < dtime(9, 45):
        return None
    range_height = orh - orl
    if range_height <= 0:
        return None
    range_pct = range_height / last.close
    if range_pct < cfg.orb_min_pct or range_pct > cfg.orb_max_pct:
        return None
    prev = candles_today[-2]
    if not (last.close > orh and prev.close <= orh):
        return None
    vw = ae.vwap(candles_today)
    if vw is None or last.close <= vw:
        return None
    or_vols = [c.volume for c in candles_today
               if dtime(9, 30) <= c.ts.astimezone(ET).time() < dtime(9, 45)
               and c.volume > 0]
    if or_vols and last.volume > 0:
        if last.volume < 0.8 * (sum(or_vols) / len(or_vols)):
            return None
    if ae.cpr_bias(last.close, levels) in ("bearish", "inside"):
        return None
    entry = last.close
    stop = (orh + orl) / 2.0 * 0.9995
    if entry - stop <= 0:
        return None
    target = entry + cfg.target_r * (entry - stop)
    return ae.Signal(symbol, "US_ORB_VWAP", "LONG", entry,
                     round(stop, 2), round(target, 2),
                     f"5m close {entry:.2f} > ORH {orh:.2f}, above VWAP "
                     f"{vw:.2f}, CPR {ae.cpr_bias(entry, levels)}")


def vwap_pullback_signal(symbol, candles_today, levels, cfg):
    if len(candles_today) < 10:
        return None
    last = candles_today[-1]
    if last.ts.astimezone(ET).time() < dtime(10, 15):
        return None
    vw = ae.vwap(candles_today)
    vw_prev = ae.vwap(candles_today[:-6])
    if vw is None or vw_prev is None or vw <= vw_prev:
        return None
    recent = candles_today[-7:-1]
    above = sum(1 for c in recent if c.close > vw * 0.999)
    if above < 5:
        return None
    pullback = candles_today[-2]
    if not (pullback.low <= vw * 1.0015 and pullback.close > vw * 0.998):
        return None
    if last.close <= pullback.high or last.close <= vw:
        return None
    earlier = candles_today[:-2]
    dips = 0
    for i, c in enumerate(earlier):
        if i < 6:
            continue
        vw_i = ae.vwap(earlier[:i + 1])
        if vw_i and c.low <= vw_i * 1.0015 and c.close > vw_i:
            dips += 1
    if dips > 0:
        return None
    if ae.cpr_bias(last.close, levels) in ("bearish", "inside"):
        return None
    entry = last.close
    stop = pullback.low * 0.999
    if entry - stop <= 0 or (entry - stop) / entry > 0.01:
        return None
    target = entry + cfg.target_r * (entry - stop)
    return ae.Signal(symbol, "US_VWAP_PULLBACK", "LONG", entry,
                     round(stop, 2), round(target, 2),
                     f"First VWAP pullback held at {vw:.2f}, trigger close "
                     f"{entry:.2f} > pullback high {pullback.high:.2f}")


def scan_symbol(symbol, candles_today, levels, cfg):
    return (orb_signal(symbol, candles_today, levels, cfg)
            or vwap_pullback_signal(symbol, candles_today, levels, cfg))


# ---------------------------------------------------------------- risk
@dataclass
class UsDayState:
    trades_taken: int = 0
    realized_pnl: float = 0.0
    open_positions: int = 0

    def can_enter(self, cfg, now):
        et = now.astimezone(ET)
        if et.weekday() >= 5:
            return False, "weekend - US market closed"
        if not in_entry_window(now, cfg):
            return False, ("outside US entry windows "
                           "09:45-12:00 / 15:00-15:30 ET")
        if self.trades_taken >= cfg.max_trades_per_day:
            return False, f"max {cfg.max_trades_per_day} trades/day reached"
        if self.realized_pnl <= -cfg.daily_loss_limit:
            return False, f"daily stop -${cfg.daily_loss_limit:.0f} hit"
        if self.open_positions >= cfg.max_open_positions:
            return False, "position already open"
        return True, "ok"


def exit_reason(position, ltp, now, cfg):
    et = now.astimezone(ET)
    if et.time() >= cfg.square_off:
        return "SQUARE_OFF_1555_ET"
    if ltp <= position["stop"]:
        return "STOP_LOSS"
    if ltp >= position["target"]:
        return "TARGET"
    held = (now - position["entry_time"]).total_seconds() / 60.0
    if held >= cfg.time_exit_minutes:
        risk = position["entry"] - position["stop"]
        if risk > 0 and (ltp - position["entry"]) < 0.5 * risk:
            return "TIME_EXIT_NO_FOLLOWTHROUGH"
    return None


def estimate_charges_us(buy_value, sell_value):
    """Estimated US round-trip: $0 commission broker + SEC/TAF fees."""
    sec = 0.0000278 * sell_value          # SEC fee on sells
    taf = 0.000166 * sell_value           # FINRA TAF approx
    return round(max(0.02, sec + taf), 2)


def simulate_fill(price, side, cfg):
    if side == "BUY":
        return round(price * (1 + cfg.slippage_pct), 2)
    return round(price * (1 - cfg.slippage_pct), 2)


def trade_pnl(entry_fill, exit_fill, qty):
    gross = (exit_fill - entry_fill) * qty
    charges = estimate_charges_us(entry_fill * qty, exit_fill * qty)
    return round(gross, 2), charges, round(gross - charges, 2)
