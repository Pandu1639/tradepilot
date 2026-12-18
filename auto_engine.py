"""
TradePilot AUTO MODE — fully automatic PAPER trading engine.

HARD SAFETY: PAPER_ONLY. This module contains no Groww order code and
must never call any real order endpoint. It only reads market data
(candles/LTP) and simulates fills against the paper account.

Strategies (from the intraday playbook):
  1. ORB + VWAP filter (main)
  2. VWAP first pullback
  3. CPR bias filter (applied to both)

Long-only v1: the existing paper account models long positions only.
Short setups are detected as bearish bias (no trade) rather than shorted.
"""
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# ---------------------------------------------------------------- safety
PAPER_ONLY = True
assert PAPER_ONLY, "Auto engine must remain paper-only"


def _env_float(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


@dataclass
class AutoConfig:
    capital: float = 10000.0
    max_risk_per_trade: float = 100.0      # ₹100 = 1% of ₹10k
    max_trades_per_day: int = 2
    daily_loss_limit: float = 200.0        # stop for day at -₹200
    max_open_positions: int = 1
    target_r: float = 2.0
    slippage_pct: float = 0.0005           # 0.05% worse fill each side
    orb_min_pct: float = 0.003             # skip range < 0.3% of price
    orb_max_pct: float = 0.012             # skip range > 1.2% of price
    entry_start: dtime = dtime(9, 30)      # no entries before 9:30 IST
    entry_end: dtime = dtime(14, 30)       # no new entries after 14:30
    square_off: dtime = dtime(15, 15)      # hard square-off 15:15 IST
    time_exit_minutes: int = 45            # no follow-through -> exit
    # 200 big liquid NSE names, scanned in rotating batches (see
    # scan_batch): 34 symbols per 60s cycle, full universe every
    # ~6 minutes (Groww rate-limit friendly; Yahoo fallback). Includes lower-priced liquid names (SBIN, ITC,
    # ONGC, NTPC, POWERGRID, COALINDIA, IOC, BPCL, VEDL, TATASTEEL,
    # BANKBARODA, PNB, CANBK, IDFCFIRSTB, BEL) so even ₹500-₹1,000
    # capital can buy at least 1 share.
    universe: tuple = (
        "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK",
        "SBIN", "ITC", "BHARTIARTL", "LT", "AXISBANK",
        "KOTAKBANK", "HINDUNILVR", "BAJFINANCE", "MARUTI", "SUNPHARMA",
        "TITAN", "ULTRACEMCO", "ASIANPAINT", "WIPRO", "HCLTECH",
        "TECHM", "ONGC", "NTPC", "POWERGRID", "COALINDIA",
        "IOC", "BPCL", "VEDL", "TATASTEEL", "HINDALCO",
        "JSWSTEEL", "ADANIENT", "ADANIPORTS", "BEL", "BANKBARODA",
        "PNB", "CANBK", "IDFCFIRSTB", "DLF", "AMBUJACEM",
        "GRASIM", "TATACONSUM", "CIPLA", "DRREDDY", "APOLLOHOSP",
        "SBILIFE", "HDFCLIFE", "BAJAJFINSV", "EICHERMOT", "HEROMOTOCO",
        "INDUSINDBK", "FEDERALBNK", "BANDHANBNK", "AUBANK", "CHOLAFIN",
        "MUTHOOTFIN", "SHRIRAMFIN", "LICHSGFIN", "PFC", "RECLTD",
        "IRFC", "SBICARD", "HDFCAMC", "ICICIGI", "ICICIPRULI",
        "LICI", "JIOFIN", "ABCAPITAL", "BSE", "MCX",
        "CDSL", "ANGELONE", "IIFL", "MANAPPURAM", "POONAWALLA",
        "TATAMOTORS", "BAJAJ-AUTO", "TVSMOTOR", "ASHOKLEY", "BHARATFORG",
        "MOTHERSON", "BOSCHLTD", "MRF", "BALKRISHNA", "APOLLOTYRE",
        "EXIDEIND", "SONACOMS", "TIINDIA", "LTIM", "MPHASIS",
        "COFORGE", "PERSISTENT", "LTTS", "OFSS", "KPITTECH",
        "TATAELXSI", "CYIENT", "DIVISLAB",
        "LUPIN", "AUROPHARMA", "TORNTPHARM", "ZYDUSLIFE", "MANKIND",
        "ALKEM", "BIOCON", "GLENMARK", "LAURUSLABS",
        "SYNGENE", "FORTIS", "MAXHEALTH", "NESTLEIND", "BRITANNIA",
        "DABUR", "MARICO", "GODREJCP", "COLPAL",
        "VBL", "UBL", "BATAINDIA", "TRENT",
        "DMART", "PAGEIND", "TATAPOWER", "ADANIGREEN",
        "JSWENERGY", "NHPC", "IGL", "MGL",
        "PETRONET", "GAIL", "OIL", "HINDPETRO", "ATGL",
        "TORNTPOWER", "NMDC", "SAIL", "JINDALSTEL", "APLAPOLLO",
        "HINDZINC", "NATIONALUM", "SHREECEM", "ACC",
        "JKCEMENT", "MACROTECH", "GODREJPROP",
        "OBEROIRLTY", "PRESTIGE", "PHOENIXLTD", "NCC",
        "KEC", "SIEMENS", "ABB", "HAVELLS", "POLYCAB",
        "CUMMINSIND", "THERMAX", "BHEL", "HAL", "BDL",
        "MAZDOCK", "COCHINSHIP", "RVNL", "IRCON",
        "CONCOR", "GMRAIRPORT", "PIDILITIND", "SRF", "PIIND",
        "DEEPAKNTR", "AARTIIND", "NAVINFLUOR", "TATACHEM", "UPL",
        "COROMANDEL", "CHAMBLFERT", "IDEA", "INDUSTOWER",
        "ZEEL", "SUNTV", "PVRINOX", "NAUKRI", "ETERNAL",
        "SWIGGY", "PAYTM", "POLICYBZR", "NYKAA", "DELHIVERY",
        "IRCTC", "INDIGO", "DIXON", "AMBER", "VOLTAS",
        "BLUESTARCO", "CROMPTON", "KAJARIACER", "ASTRAL",
        "SUPREMEIND", "KEI", "HUDCO", "IREDA",
    )
    scan_batch_size: int = 34   # symbols per 60s cycle, rotating

    @classmethod
    def from_env(cls):
        cfg = cls()
        cfg.capital = _env_float("AUTO_CAPITAL", cfg.capital)
        cfg.max_risk_per_trade = _env_float("AUTO_MAX_RISK", cfg.max_risk_per_trade)
        cfg.daily_loss_limit = _env_float("AUTO_DAILY_LOSS_LIMIT", cfg.daily_loss_limit)
        symbols = (os.getenv("AUTO_UNIVERSE") or "").strip()
        if symbols:
            cfg.universe = tuple(
                s.strip().upper() for s in symbols.split(",") if s.strip()
            )[:200]
        return cfg


def scan_batch(universe, cycle_index, batch_size=10):
    """Rotating slice of the universe for one scan cycle.

    Cycle 0 -> symbols 0-9, cycle 1 -> 10-19, cycle 2 -> 20-29,
    cycle 3 -> 0-9 ... so a 30-symbol universe is fully covered
    every 3 minutes while each 60s cycle still fetches only
    batch_size symbols (Groww rate-limit friendly).
    """
    universe = tuple(universe)
    if not universe or batch_size <= 0:
        return ()
    batches = (len(universe) + batch_size - 1) // batch_size
    start = (cycle_index % batches) * batch_size
    return universe[start:start + batch_size]


# ---------------------------------------------------------------- candles
@dataclass
class Candle:
    ts: datetime          # timezone-aware IST, candle start time
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def parse_candles(raw):
    """Parse Groww candle payloads: list of [ts,o,h,l,c,v] or dicts."""
    candles = []
    if not raw:
        return candles
    if isinstance(raw, dict):
        raw = raw.get("candles") or raw.get("data") or []
    for row in raw:
        try:
            if isinstance(row, dict):
                ts_raw = row.get("timestamp") or row.get("time") or row.get("date")
                o = row.get("open"); h = row.get("high")
                l = row.get("low"); c = row.get("close")
                v = row.get("volume") or 0
            else:
                ts_raw, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
                v = row[5] if len(row) > 5 else 0
            ts = _parse_ts(ts_raw)
            if ts is None or None in (o, h, l, c):
                continue
            candles.append(Candle(ts, float(o), float(h), float(l),
                                  float(c), float(v or 0)))
        except (TypeError, ValueError, IndexError):
            continue
    candles.sort(key=lambda x: x.ts)
    return candles


def _parse_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # epoch seconds or milliseconds
        secs = value / 1000.0 if value > 1e11 else float(value)
        return datetime.fromtimestamp(secs, tz=IST)
    text = str(value).strip()
    if text.replace(".", "", 1).isdigit():
        return _parse_ts(float(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def today_candles(candles, now):
    return [c for c in candles if c.ts.date() == now.date()]


def completed_candles(candles, now, minutes=5):
    """Drop the still-forming last candle."""
    return [c for c in candles
            if c.ts + timedelta(minutes=minutes) <= now]


# ---------------------------------------------------------------- indicators
def vwap(candles):
    total_pv = 0.0
    total_v = 0.0
    for c in candles:
        typical = (c.high + c.low + c.close) / 3.0
        vol = c.volume if c.volume > 0 else 1.0
        total_pv += typical * vol
        total_v += vol
    return total_pv / total_v if total_v else None


def opening_range(candles):
    """9:15-9:30 IST range from 5-min candles."""
    window = [c for c in candles
              if dtime(9, 15) <= c.ts.time() < dtime(9, 30)]
    if len(window) < 2:
        return None
    return max(c.high for c in window), min(c.low for c in window)


def cpr(prev_high, prev_low, prev_close):
    pivot = (prev_high + prev_low + prev_close) / 3.0
    bc = (prev_high + prev_low) / 2.0
    tc = 2 * pivot - bc
    if tc < bc:
        tc, bc = bc, tc
    return {
        "pivot": pivot, "tc": tc, "bc": bc,
        "r1": 2 * pivot - prev_low, "s1": 2 * pivot - prev_high,
        "r2": pivot + (prev_high - prev_low),
        "s2": pivot - (prev_high - prev_low),
        "width_pct": (tc - bc) / prev_close if prev_close else 0.0,
    }


def cpr_bias(price, levels):
    if levels is None:
        return "unknown"
    if price > levels["tc"]:
        return "bullish"
    if price < levels["bc"]:
        return "bearish"
    return "inside"          # no-trade zone


def position_qty(entry, stop, max_risk, cash_available):
    """qty = risk / |entry-stop|, capped by cash (no margin)."""
    per_share_risk = abs(entry - stop)
    if per_share_risk <= 0 or entry <= 0:
        return 0
    qty = int(max_risk // per_share_risk)
    affordable = int(cash_available // entry)
    return max(0, min(qty, affordable))


def estimate_charges(buy_value, sell_value):
    """Estimated intraday equity round-trip charges (₹)."""
    brokerage = min(20.0, 0.0003 * buy_value) + min(20.0, 0.0003 * sell_value)
    stt = 0.00025 * sell_value
    exchange = 0.0000307 * (buy_value + sell_value)
    sebi = 0.000001 * (buy_value + sell_value)
    stamp = 0.00003 * buy_value
    gst = 0.18 * (brokerage + exchange + sebi)
    return round(brokerage + stt + exchange + sebi + stamp + gst, 2)


# ---------------------------------------------------------------- signals
@dataclass
class Signal:
    symbol: str
    strategy: str
    direction: str = "LONG"
    entry: float = 0.0
    stop: float = 0.0
    target: float = 0.0
    reason: str = ""


def orb_signal(symbol, candles_today, levels, cfg):
    """ORB long: 5-min close above ORH, above VWAP, volume expansion,
    CPR not bearish. candles_today must be completed candles only."""
    if len(candles_today) < 4:
        return None
    rng = opening_range(candles_today)
    if not rng:
        return None
    orh, orl = rng
    last = candles_today[-1]
    if last.ts.time() < dtime(9, 30):
        return None
    range_height = orh - orl
    if range_height <= 0:
        return None
    range_pct = range_height / last.close
    if range_pct < cfg.orb_min_pct or range_pct > cfg.orb_max_pct:
        return None
    # breakout must be fresh: previous candle not already above ORH
    prev = candles_today[-2]
    if not (last.close > orh and prev.close <= orh):
        return None
    vw = vwap(candles_today)
    if vw is None or last.close <= vw:
        return None
    # volume expansion vs average of opening-range candles
    or_vols = [c.volume for c in candles_today
               if dtime(9, 15) <= c.ts.time() < dtime(9, 30) and c.volume > 0]
    if or_vols and last.volume > 0:
        if last.volume < 0.8 * (sum(or_vols) / len(or_vols)):
            return None
    if cpr_bias(last.close, levels) in ("bearish", "inside"):
        return None
    entry = last.close
    stop = (orh + orl) / 2.0
    stop *= 0.9995  # small buffer
    if entry - stop <= 0:
        return None
    target = entry + cfg.target_r * (entry - stop)
    return Signal(symbol, "ORB_VWAP", "LONG", entry, round(stop, 2),
                  round(target, 2),
                  f"5m close {entry:.2f} > ORH {orh:.2f}, above VWAP "
                  f"{vw:.2f}, CPR {cpr_bias(entry, levels)}")


def vwap_pullback_signal(symbol, candles_today, levels, cfg):
    """First VWAP pullback in an uptrend (long only)."""
    if len(candles_today) < 10:
        return None
    last = candles_today[-1]
    if last.ts.time() < dtime(9, 45):
        return None
    vw = vwap(candles_today)
    vw_prev = vwap(candles_today[:-6])
    if vw is None or vw_prev is None or vw <= vw_prev:
        return None  # VWAP must slope up
    # uptrend: most of last 6 closes above their running VWAP approx —
    # use current VWAP as reference with tolerance
    recent = candles_today[-7:-1]
    above = sum(1 for c in recent if c.close > vw * 0.999)
    if above < 5:
        return None
    pullback = candles_today[-2]
    # pullback candle dipped to VWAP (within 0.15%) and held above it
    if not (pullback.low <= vw * 1.0015 and pullback.close > vw * 0.998):
        return None
    # trigger: last candle closes above pullback high
    if last.close <= pullback.high or last.close <= vw:
        return None
    # first pullback only: no earlier dip to VWAP in today's session
    earlier = candles_today[:-2]
    dips = 0
    for i, c in enumerate(earlier):
        if i < 6:
            continue
        vw_i = vwap(earlier[:i + 1])
        if vw_i and c.low <= vw_i * 1.0015 and c.close > vw_i:
            dips += 1
    if dips > 0:
        return None
    if cpr_bias(last.close, levels) in ("bearish", "inside"):
        return None
    entry = last.close
    stop = pullback.low * 0.999
    if entry - stop <= 0 or (entry - stop) / entry > 0.01:
        return None  # stop too wide (>1%) — skip
    target = entry + cfg.target_r * (entry - stop)
    return Signal(symbol, "VWAP_PULLBACK", "LONG", entry, round(stop, 2),
                  round(target, 2),
                  f"First VWAP pullback held at {vw:.2f}, trigger close "
                  f"{entry:.2f} > pullback high {pullback.high:.2f}")


def scan_symbol(symbol, candles_today, levels, cfg):
    return (orb_signal(symbol, candles_today, levels, cfg)
            or vwap_pullback_signal(symbol, candles_today, levels, cfg))


# ---------------------------------------------------------------- risk state
@dataclass
class DayState:
    trades_taken: int = 0
    realized_pnl: float = 0.0
    open_positions: int = 0

    def can_enter(self, cfg, now):
        if not (cfg.entry_start <= now.time() <= cfg.entry_end):
            return False, "outside entry window 09:30-14:30 IST"
        if now.weekday() >= 5:
            return False, "weekend"
        if self.trades_taken >= cfg.max_trades_per_day:
            return False, f"max {cfg.max_trades_per_day} trades/day reached"
        if self.realized_pnl <= -cfg.daily_loss_limit:
            return False, f"daily stop -₹{cfg.daily_loss_limit:.0f} hit"
        if self.open_positions >= cfg.max_open_positions:
            return False, "position already open"
        return True, "ok"


def exit_reason(position, ltp, now, cfg):
    """position: dict with stop, target, entry_time (datetime IST)."""
    if now.time() >= cfg.square_off:
        return "SQUARE_OFF_1515"
    if ltp <= position["stop"]:
        return "STOP_LOSS"
    if ltp >= position["target"]:
        return "TARGET"
    held = (now - position["entry_time"]).total_seconds() / 60.0
    if held >= cfg.time_exit_minutes:
        # no follow-through: less than +0.5R after time limit
        risk = position["entry"] - position["stop"]
        if risk > 0 and (ltp - position["entry"]) < 0.5 * risk:
            return "TIME_EXIT_NO_FOLLOWTHROUGH"
    return None


def simulate_fill(price, side, cfg):
    """Paper fill at LTP with slippage against us."""
    if side == "BUY":
        return round(price * (1 + cfg.slippage_pct), 2)
    return round(price * (1 - cfg.slippage_pct), 2)


def trade_pnl(entry_fill, exit_fill, qty):
    gross = (exit_fill - entry_fill) * qty
    charges = estimate_charges(entry_fill * qty, exit_fill * qty)
    return round(gross, 2), charges, round(gross - charges, 2)
