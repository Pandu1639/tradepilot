"""Unit tests for US paper auto engine. Run: python3 -m pytest test_us_auto_engine.py -q"""
from datetime import datetime, timedelta

import auto_engine as ae
import us_auto_engine as us

CFG = us.UsAutoConfig()


def et(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=us.ET)


def candle(ts, o, h, l, c, v=100000):
    return ae.Candle(ts, o, h, l, c, v)


# ---- session / timezone logic (Dec 17 2026 is Thursday, winter EST)
def test_winter_session_ist_label():
    now = et(2026, 12, 17, 10, 0)
    assert us.session_ist_label(now, CFG) == "20:00-02:30 IST"
    assert "20:15-22:30" in us.entry_windows_ist_label(now, CFG)


def test_summer_session_ist_label():
    now = et(2026, 7, 16, 10, 0)  # Thursday, EDT
    assert us.session_ist_label(now, CFG) == "19:00-01:30 IST"


def test_market_open_and_windows():
    assert us.is_market_open(et(2026, 12, 17, 9, 30), CFG)
    assert us.is_market_open(et(2026, 12, 17, 15, 59), CFG)
    assert not us.is_market_open(et(2026, 12, 17, 9, 29), CFG)
    assert not us.is_market_open(et(2026, 12, 17, 16, 1), CFG)
    assert not us.is_market_open(et(2026, 12, 19, 11, 0), CFG)  # Saturday
    assert us.in_entry_window(et(2026, 12, 17, 9, 45), CFG)
    assert us.in_entry_window(et(2026, 12, 17, 11, 59), CFG)
    assert not us.in_entry_window(et(2026, 12, 17, 13, 0), CFG)  # midday
    assert us.in_entry_window(et(2026, 12, 17, 15, 15), CFG)
    assert not us.in_entry_window(et(2026, 12, 17, 15, 45), CFG)
    # IST input converts correctly: 20:30 IST = 10:00 EST
    ist = datetime(2026, 12, 17, 20, 30, tzinfo=us.IST)
    assert us.is_market_open(ist, CFG)
    ist_closed = datetime(2026, 12, 17, 16, 40, tzinfo=us.IST)
    assert not us.is_market_open(ist_closed, CFG)


def test_day_state_limits():
    now = et(2026, 12, 17, 10, 0)
    assert us.UsDayState().can_enter(CFG, now)[0]
    assert not us.UsDayState(trades_taken=2).can_enter(CFG, now)[0]
    assert not us.UsDayState(realized_pnl=-20).can_enter(CFG, now)[0]
    assert not us.UsDayState(open_positions=1).can_enter(CFG, now)[0]


# ---- signals
def orb_candles(breakout_close=203.0, breakout_vol=150000):
    base = et(2026, 12, 17, 9, 30)
    rows = [
        (200, 201, 199.5, 200.5),   # 9:30
        (200.5, 201.5, 200, 201),   # 9:35
        (201, 201.8, 200.4, 201.2), # 9:40  ORH=201.8 ORL=199.5
        (201.2, 201.6, 200.8, 201.4),  # 9:45 below ORH
        (201.4, breakout_close + 0.2, 201.3, breakout_close),  # 9:50
    ]
    return [candle(base + timedelta(minutes=5 * i), *r,
                   v=(breakout_vol if i == 4 else 100000))
            for i, r in enumerate(rows)]


def test_orb_signal_fires():
    levels = ae.cpr(199, 196, 198)  # tc below price -> bullish
    sig = us.orb_signal("AAPL", orb_candles(), levels, CFG)
    assert sig and sig.strategy == "US_ORB_VWAP"
    assert sig.stop < sig.entry < sig.target


def test_orb_no_signal_inside_range():
    levels = ae.cpr(199, 196, 198)
    assert us.orb_signal("AAPL", orb_candles(201.5), levels, CFG) is None


def test_orb_blocked_by_cpr_inside():
    levels = ae.cpr(208, 199, 202)  # CPR 202.5-203.5 containing price
    assert ae.cpr_bias(203.0, levels) == "inside"
    assert us.orb_signal("AAPL", orb_candles(), levels, CFG) is None


def test_orb_blocked_low_volume():
    levels = ae.cpr(199, 196, 198)
    assert us.orb_signal("AAPL", orb_candles(breakout_vol=1000),
                         levels, CFG) is None


# ---- sizing / pnl / exit
def test_position_sizing_us():
    # $10 risk, $2/share risk -> 5 shares, cash-capped
    assert ae.position_qty(200, 198, 10, 10000) == 5
    assert ae.position_qty(200, 198, 10, 500) == 2
    assert ae.position_qty(200, 200, 10, 10000) == 0


def test_trade_pnl_and_charges():
    gross, charges, net = us.trade_pnl(200.10, 204.00, 5)
    assert gross == 19.5 and 0 < charges < 1 and net == round(gross - charges, 2)


def test_exit_reasons():
    pos = {"entry": 200, "stop": 198, "target": 204,
           "entry_time": et(2026, 12, 17, 10, 0)}
    assert us.exit_reason(pos, 204.5, et(2026, 12, 17, 10, 30), CFG) == "TARGET"
    assert us.exit_reason(pos, 197.5, et(2026, 12, 17, 10, 30), CFG) == "STOP_LOSS"
    assert us.exit_reason(pos, 201, et(2026, 12, 17, 15, 56), CFG) == "SQUARE_OFF_1555_ET"
    assert us.exit_reason(pos, 200.2, et(2026, 12, 17, 11, 0), CFG) == "TIME_EXIT_NO_FOLLOWTHROUGH"
    assert us.exit_reason(pos, 201, et(2026, 12, 17, 10, 20), CFG) is None


# ---- yahoo parsing
def test_parse_yahoo_chart():
    base = int(et(2026, 12, 17, 9, 30).timestamp())
    payload = {"chart": {"result": [{
        "timestamp": [base, base + 300, base + 600],
        "indicators": {"quote": [{
            "open": [200, 201, None], "high": [201, 202, 203],
            "low": [199, 200, 201], "close": [200.5, 201.5, 202],
            "volume": [1000, 2000, 3000]}]}}]}}
    candles = us.parse_yahoo_chart(payload)
    assert len(candles) == 2  # None row dropped
    assert candles[0].ts.astimezone(us.ET).hour == 9
    assert us.parse_yahoo_chart({}) == []


def test_session_candles_filter():
    now = et(2026, 12, 17, 11, 0)
    rows = [candle(et(2026, 12, 16, 10, 0), 1, 1, 1, 1),
            candle(et(2026, 12, 17, 9, 0), 1, 1, 1, 1),   # pre-market
            candle(et(2026, 12, 17, 9, 30), 1, 1, 1, 1)]
    assert len(us.session_candles(rows, now)) == 1


def test_universe_and_paper_only():
    assert us.PAPER_ONLY and ae.PAPER_ONLY
    assert len(CFG.universe) == 200
    assert len(set(CFG.universe)) == 200
    assert CFG.scan_batch_size == 34
    assert CFG.capital == 10000 and CFG.max_risk_per_trade == 10
