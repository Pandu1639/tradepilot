"""Unit tests for the PAPER auto engine. Run: python -m pytest test_auto_engine.py -q"""
from datetime import datetime, timedelta

import auto_engine as ae

CFG = ae.AutoConfig()
DAY = datetime(2026, 12, 17, tzinfo=ae.IST)  # Thursday


def candle(hh, mm, o, h, l, c, v=1000):
    return ae.Candle(DAY.replace(hour=hh, minute=mm), o, h, l, c, v)


def orb_candles(breakout_close=1010.0, breakout_vol=2000):
    # OR 9:15-9:30: high 1005, low 995 (range 1% of price)
    return [
        candle(9, 15, 1000, 1004, 996, 1002, 1000),
        candle(9, 20, 1002, 1005, 998, 1001, 1000),
        candle(9, 25, 1001, 1003, 995, 1000, 1000),
        candle(9, 30, 1000, 1012, 1000, breakout_close, breakout_vol),
    ]


LEVELS_BULL = ae.cpr(1010, 980, 1000)   # TC below 1010
LEVELS_BEAR = ae.cpr(1100, 1050, 1060)  # price far below BC


def test_paper_only_guard():
    assert ae.PAPER_ONLY is True


def test_cpr_calc():
    lv = ae.cpr(110, 90, 100)
    assert lv["pivot"] == 100
    assert lv["bc"] == 100 and lv["tc"] == 100
    lv2 = ae.cpr(120, 90, 110)
    assert abs(lv2["pivot"] - 106.667) < 0.01
    assert lv2["tc"] > lv2["bc"]
    assert ae.cpr_bias(lv2["tc"] + 1, lv2) == "bullish"
    assert ae.cpr_bias(lv2["bc"] - 1, lv2) == "bearish"
    assert ae.cpr_bias((lv2["tc"] + lv2["bc"]) / 2, lv2) == "inside"


def test_vwap():
    cs = [candle(9, 15, 100, 102, 98, 100, 100),
          candle(9, 20, 110, 112, 108, 110, 300)]
    assert abs(ae.vwap(cs) - 107.5) < 0.01


def test_opening_range():
    assert ae.opening_range(orb_candles()) == (1005, 995)


def test_orb_signal_fires():
    sig = ae.orb_signal("RELIANCE", orb_candles(), LEVELS_BULL, CFG)
    assert sig is not None
    assert sig.strategy == "ORB_VWAP"
    assert sig.entry == 1010.0
    assert sig.stop < 1000  # range midpoint 1000 minus buffer
    assert abs(sig.target - (1010 + 2 * (1010 - sig.stop))) < 0.01


def test_orb_no_signal_inside_range():
    assert ae.orb_signal("X", orb_candles(breakout_close=1003),
                         LEVELS_BULL, CFG) is None


def test_orb_blocked_by_bearish_cpr():
    assert ae.orb_signal("X", orb_candles(), LEVELS_BEAR, CFG) is None


def test_orb_range_too_wide_skipped():
    cs = [
        candle(9, 15, 1000, 1030, 970, 1000, 1000),
        candle(9, 20, 1000, 1025, 975, 1005, 1000),
        candle(9, 25, 1005, 1020, 980, 1010, 1000),
        candle(9, 30, 1010, 1040, 1010, 1035, 3000),
    ]
    assert ae.orb_signal("X", cs, LEVELS_BULL, CFG) is None


def test_orb_low_volume_blocked():
    assert ae.orb_signal("X", orb_candles(breakout_vol=100),
                         LEVELS_BULL, CFG) is None


def pullback_candles():
    # Steady uptrend above rising VWAP, dip to VWAP, trigger up.
    cs = []
    price = 1000.0
    t = DAY.replace(hour=9, minute=15)
    for i in range(12):  # 9:15 -> 10:10 rising
        cs.append(ae.Candle(t + timedelta(minutes=5 * i),
                            price, price + 3, price - 1, price + 2, 1000))
        price += 2
    vw = ae.vwap(cs)
    # pullback candle: low touches VWAP, closes above it
    cs.append(ae.Candle(t + timedelta(minutes=60),
                        price, vw + 6, vw + 0.5, vw + 4, 800))
    # trigger candle closes above pullback high
    cs.append(ae.Candle(t + timedelta(minutes=65),
                        vw + 4, vw + 9, vw + 3, vw + 8, 1500))
    return cs


def test_vwap_pullback_signal():
    cs = pullback_candles()
    sig = ae.vwap_pullback_signal("INFY", cs, LEVELS_BULL, CFG)
    assert sig is not None, "expected first-pullback signal"
    assert sig.strategy == "VWAP_PULLBACK"
    assert sig.stop < sig.entry < sig.target


def test_position_qty_risk_and_cash_cap():
    assert ae.position_qty(1010, 1000, 100, 10000) == 9   # cash caps at 9
    assert ae.position_qty(500, 490, 100, 10000) == 10    # risk caps at 10
    assert ae.position_qty(500, 500, 100, 10000) == 0
    assert ae.position_qty(20000, 19900, 100, 10000) == 0  # unaffordable


def test_charges_estimate():
    ch = ae.estimate_charges(10000, 10000)
    assert 10 < ch < 25  # playbook: ~₹13-18 per ₹10k round trip


def test_day_state_limits():
    now = DAY.replace(hour=10, minute=0)
    assert ae.DayState(0, 0, 0).can_enter(CFG, now)[0]
    assert not ae.DayState(2, 0, 0).can_enter(CFG, now)[0]       # max trades
    assert not ae.DayState(1, -200, 0).can_enter(CFG, now)[0]    # daily stop
    assert not ae.DayState(0, 0, 1).can_enter(CFG, now)[0]       # position open
    early = DAY.replace(hour=9, minute=20)
    assert not ae.DayState(0, 0, 0).can_enter(CFG, early)[0]     # before 9:30
    late = DAY.replace(hour=14, minute=45)
    assert not ae.DayState(0, 0, 0).can_enter(CFG, late)[0]      # after 14:30


def test_exit_reasons():
    pos = {"entry": 1010.0, "stop": 1000.0, "target": 1030.0,
           "entry_time": DAY.replace(hour=9, minute=35)}
    assert ae.exit_reason(pos, 999, DAY.replace(hour=10), CFG) == "STOP_LOSS"
    assert ae.exit_reason(pos, 1031, DAY.replace(hour=10), CFG) == "TARGET"
    assert ae.exit_reason(pos, 1012, DAY.replace(hour=15, minute=16),
                          CFG) == "SQUARE_OFF_1515"
    # 50 min held, only +0.2R -> time exit
    assert ae.exit_reason(pos, 1012, DAY.replace(hour=10, minute=25),
                          CFG) == "TIME_EXIT_NO_FOLLOWTHROUGH"
    # 50 min held, +1R -> keep holding
    assert ae.exit_reason(pos, 1020, DAY.replace(hour=10, minute=25),
                          CFG) is None
    assert ae.exit_reason(pos, 1012, DAY.replace(hour=9, minute=50),
                          CFG) is None


def test_simulate_fill_and_pnl():
    buy = ae.simulate_fill(1000, "BUY", CFG)
    sell = ae.simulate_fill(1020, "SELL", CFG)
    assert buy > 1000 and sell < 1020
    gross, charges, net = ae.trade_pnl(buy, sell, 9)
    assert net == round(gross - charges, 2) and charges > 0


def test_parse_candles_groww_formats():
    epoch = int(DAY.replace(hour=9, minute=15).timestamp())
    raw = [[epoch, 100, 105, 99, 103, 5000],
           [epoch + 300, 103, 106, 101, 104, 6000]]
    cs = ae.parse_candles(raw)
    assert len(cs) == 2 and cs[0].close == 103 and cs[0].ts.hour == 9
    raw_ms = [[epoch * 1000, 100, 105, 99, 103, 5000]]
    assert ae.parse_candles(raw_ms)[0].ts.hour == 9
    raw_dict = [{"timestamp": "2026-12-17 09:15:00", "open": 1,
                 "high": 2, "low": 0.5, "close": 1.5, "volume": 10}]
    assert ae.parse_candles(raw_dict)[0].close == 1.5
    assert ae.parse_candles(None) == []
    assert ae.parse_candles({"candles": raw})[1].volume == 6000


def test_universe_expanded_200_liquid():
    assert len(CFG.universe) == 200
    assert len(set(CFG.universe)) == 200
    for s in ("RELIANCE", "SBIN", "ITC", "ONGC", "NTPC", "COALINDIA",
              "IOC", "BPCL", "VEDL", "TATASTEEL", "KOTAKBANK", "TECHM",
              "JSWSTEEL", "ADANIENT", "BEL", "PNB", "CANBK", "DLF"):
        assert s in CFG.universe
    # risk limits unchanged by the expansion
    assert CFG.capital == 10000 and CFG.max_risk_per_trade == 100
    assert CFG.max_trades_per_day == 2 and CFG.daily_loss_limit == 200


def test_scan_batch_rotation_covers_universe():
    batches = [ae.scan_batch(CFG.universe, i, CFG.scan_batch_size)
               for i in range(6)]
    assert [len(b) for b in batches] == [34, 34, 34, 34, 34, 30]
    seen = [s for b in batches for s in b]
    assert seen == list(CFG.universe)          # full cover, no repeats
    assert ae.scan_batch(CFG.universe, 6, CFG.scan_batch_size) == batches[0]
    assert ae.scan_batch((), 0, 10) == ()
    assert ae.scan_batch(("A", "B"), 5, 10) == ("A", "B")


def test_completed_candles_drops_forming():
    cs = orb_candles()
    now = DAY.replace(hour=9, minute=33)
    done = ae.completed_candles(cs, now)
    assert len(done) == 3  # 9:30 candle not complete until 9:35
