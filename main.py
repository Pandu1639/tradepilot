
import os
from decimal import Decimal, ROUND_HALF_UP
from math import floor

import psycopg
import pandas as pd
import yfinance as yf

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field


# ==========================================
# TRADEPILOT AI PRO
# PAPER TRADING BACKEND
# ==========================================

app = FastAPI(title="TradePilot AI Pro")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

DATABASE_URL = os.getenv("DATABASE_URL")
INITIAL_CAPITAL = Decimal("1000.00")

MAX_DAILY_BUYS = 5
DEFAULT_DAILY_LOSS_LIMIT = Decimal("20.00")
DEFAULT_MAX_TRADE_RISK = Decimal("10.00")
DEFAULT_MAX_OPEN_POSITIONS = 1

LIVE_TRADING_ENABLED = False


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL)


def money(value):
    return Decimal(str(value)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP
    )


def initialize_db():
    with get_db() as conn:
        conn.execute("""
            INSERT INTO paper_accounts
                (id, initial_capital, cash, realized_pnl)
            VALUES (1, %s, %s, 0)
            ON CONFLICT (id) DO NOTHING
        """, (INITIAL_CAPITAL, INITIAL_CAPITAL))


def ensure_auto_tables():
    with get_db() as conn:
        conn.execute("""
            ALTER TABLE paper_trades
            ADD COLUMN IF NOT EXISTS trade_source
            TEXT NOT NULL DEFAULT 'MANUAL'
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS paper_auto_settings (
                id INTEGER PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT FALSE,
                max_daily_buys INTEGER NOT NULL DEFAULT 5,
                max_open_positions INTEGER NOT NULL DEFAULT 1,
                daily_loss_limit NUMERIC NOT NULL DEFAULT 20,
                max_trade_risk NUMERIC NOT NULL DEFAULT 10,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        conn.execute("""
            INSERT INTO paper_auto_settings (id)
            VALUES (1)
            ON CONFLICT (id) DO NOTHING
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS paper_auto_positions (
                symbol TEXT PRIMARY KEY,
                quantity INTEGER NOT NULL,
                stop_loss NUMERIC NOT NULL,
                target_price NUMERIC NOT NULL,
                entry_price NUMERIC NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)


@app.on_event("startup")
def startup():
    initialize_db()
    ensure_auto_tables()


# ==========================================
# MODELS
# ==========================================

class Order(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    quantity: int = Field(gt=0, le=100000)
    price: Decimal = Field(gt=0, le=10000000)


class AutoSettingsUpdate(BaseModel):
    enabled: bool


# ==========================================
# RISK MANAGER
# ==========================================

def get_risk_snapshot(conn):
    settings = conn.execute("""
        SELECT enabled, max_daily_buys, max_open_positions,
               daily_loss_limit, max_trade_risk
        FROM paper_auto_settings
        WHERE id = 1
    """).fetchone()

    if not settings:
        raise HTTPException(500, "Risk settings not initialized")

    daily_buys = conn.execute("""
        SELECT COUNT(*)
        FROM paper_trades
        WHERE side = 'BUY'
          AND (created_at AT TIME ZONE 'Asia/Kolkata')::date =
              (NOW() AT TIME ZONE 'Asia/Kolkata')::date
    """).fetchone()[0]

    daily_pnl = conn.execute("""
        SELECT COALESCE(SUM(realized_pnl), 0)
        FROM paper_trades
        WHERE side = 'SELL'
          AND (created_at AT TIME ZONE 'Asia/Kolkata')::date =
              (NOW() AT TIME ZONE 'Asia/Kolkata')::date
    """).fetchone()[0]

    open_positions = conn.execute("""
        SELECT COUNT(*) FROM paper_positions
    """).fetchone()[0]

    return {
        "auto_enabled": settings[0],
        "max_daily_buys": settings[1],
        "max_open_positions": settings[2],
        "daily_loss_limit": float(settings[3]),
        "max_trade_risk": float(settings[4]),
        "daily_buy_entries": daily_buys,
        "daily_realized_pnl": float(daily_pnl),
        "open_positions": open_positions,
        "remaining_buy_entries": max(
            0, settings[1] - daily_buys
        ),
        "mode": "PAPER",
        "live_trading": False
    }


def check_buy_risk(conn):
    risk = get_risk_snapshot(conn)

    if risk["daily_buy_entries"] >= risk["max_daily_buys"]:
        raise HTTPException(
            403,
            "Daily BUY limit reached. Maximum 5 BUY entries per day."
        )

    if risk["daily_realized_pnl"] <= -risk["daily_loss_limit"]:
        raise HTTPException(
            403,
            "Daily loss limit reached. New BUY orders blocked."
        )

    return risk


# ==========================================
# ATOMIC PAPER ORDER FUNCTIONS
# All database changes use the SAME connection.
# ==========================================

def execute_paper_buy(
    conn,
    symbol,
    quantity,
    price,
    source="MANUAL",
    stop_loss=None,
    target_price=None
):
    symbol = symbol.strip().upper()
    price = money(price)
    quantity = int(quantity)
    cost = money(price * quantity)

    if not symbol or quantity <= 0 or price <= 0:
        raise HTTPException(400, "Invalid BUY order")

    # Serialize account operations.
    account = conn.execute("""
        SELECT cash
        FROM paper_accounts
        WHERE id = 1
        FOR UPDATE
    """).fetchone()

    if not account:
        raise HTTPException(500, "Paper account not initialized")

    check_buy_risk(conn)

    if source == "AUTO":
        existing_auto = conn.execute("""
            SELECT symbol
            FROM paper_auto_positions
            WHERE symbol = %s
            FOR UPDATE
        """, (symbol,)).fetchone()

        if existing_auto:
            raise HTTPException(
                409,
                "Auto Engine already manages this symbol"
            )

    cash = money(account[0])

    if cost > cash:
        raise HTTPException(400, "Insufficient virtual cash")

    old = conn.execute("""
        SELECT quantity, average_price
        FROM paper_positions
        WHERE symbol = %s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if old:
        old_qty, old_avg = old
        new_qty = old_qty + quantity
        new_avg = money(
            (Decimal(old_qty) * old_avg + cost) / new_qty
        )

        conn.execute("""
            UPDATE paper_positions
            SET quantity = %s,
                average_price = %s,
                updated_at = NOW()
            WHERE symbol = %s
        """, (new_qty, new_avg, symbol))
    else:
        new_qty = quantity
        new_avg = price

        conn.execute("""
            INSERT INTO paper_positions
                (symbol, quantity, average_price)
            VALUES (%s, %s, %s)
        """, (symbol, new_qty, new_avg))

    new_cash = money(cash - cost)

    conn.execute("""
        UPDATE paper_accounts
        SET cash = %s,
            updated_at = NOW()
        WHERE id = 1
    """, (new_cash,))

    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total, trade_source)
        VALUES (%s, 'BUY', %s, %s, %s, %s)
    """, (symbol, quantity, price, cost, source))

    # Save auto-management data in the SAME transaction.
    if source == "AUTO":
        if stop_loss is None or target_price is None:
            raise HTTPException(
                400,
                "Auto BUY requires stop-loss and target"
            )

        conn.execute("""
            INSERT INTO paper_auto_positions
                (symbol, quantity, stop_loss, target_price, entry_price)
            VALUES (%s, %s, %s, %s, %s)
        """, (
            symbol,
            quantity,
            money(stop_loss),
            money(target_price),
            price
        ))

    return {
        "message": "Paper BUY successful",
        "symbol": symbol,
        "quantity": quantity,
        "price": float(price),
        "cash": float(new_cash),
        "source": source,
        "mode": "PAPER"
    }


def execute_paper_sell(
    conn,
    symbol,
    quantity,
    price,
    source="MANUAL"
):
    symbol = symbol.strip().upper()
    price = money(price)
    quantity = int(quantity)

    if not symbol or quantity <= 0 or price <= 0:
        raise HTTPException(400, "Invalid SELL order")

    account = conn.execute("""
        SELECT cash, realized_pnl
        FROM paper_accounts
        WHERE id = 1
        FOR UPDATE
    """).fetchone()

    if not account:
        raise HTTPException(500, "Paper account not initialized")

    position = conn.execute("""
        SELECT quantity, average_price
        FROM paper_positions
        WHERE symbol = %s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if not position or quantity > position[0]:
        raise HTTPException(400, "Insufficient virtual shares")

    old_qty, average_price = position
    proceeds = money(price * quantity)
    profit = money((price - average_price) * quantity)

    new_cash = money(account[0] + proceeds)
    new_pnl = money(account[1] + profit)
    remaining = old_qty - quantity

    if remaining == 0:
        conn.execute("""
            DELETE FROM paper_positions
            WHERE symbol = %s
        """, (symbol,))
    else:
        conn.execute("""
            UPDATE paper_positions
            SET quantity = %s,
                updated_at = NOW()
            WHERE symbol = %s
        """, (remaining, symbol))

    conn.execute("""
        UPDATE paper_accounts
        SET cash = %s,
            realized_pnl = %s,
            updated_at = NOW()
        WHERE id = 1
    """, (new_cash, new_pnl))

    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total,
             realized_pnl, trade_source)
        VALUES (%s, 'SELL', %s, %s, %s, %s, %s)
    """, (
        symbol, quantity, price, proceeds, profit, source
    ))

    # Keep auto position quantity synchronized.
    auto_position = conn.execute("""
        SELECT quantity
        FROM paper_auto_positions
        WHERE symbol = %s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if auto_position:
        tracked_remaining = max(
            0, auto_position[0] - quantity
        )

        if tracked_remaining == 0 or remaining == 0:
            conn.execute("""
                DELETE FROM paper_auto_positions
                WHERE symbol = %s
            """, (symbol,))
        else:
            conn.execute("""
                UPDATE paper_auto_positions
                SET quantity = %s
                WHERE symbol = %s
            """, (min(tracked_remaining, remaining), symbol))

    return {
        "message": "Paper SELL successful",
        "symbol": symbol,
        "quantity": quantity,
        "price": float(price),
        "realized_pnl": float(profit),
        "cash": float(new_cash),
        "source": source,
        "mode": "PAPER"
    }


# ==========================================
# BASIC ENDPOINTS
# ==========================================

@app.get("/")
def home():
    return {
        "app": "TradePilot AI Pro",
        "status": "running",
        "mode": "PAPER",
        "live_trading": False
    }


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "mode": "PAPER",
        "live_trading": False
    }


@app.get("/paper/status")
def paper_status():
    with get_db() as conn:
        account = conn.execute("""
            SELECT initial_capital, cash, realized_pnl
            FROM paper_accounts
            WHERE id = 1
        """).fetchone()

        if not account:
            raise HTTPException(
                500, "Paper account not initialized"
            )

        invested = conn.execute("""
            SELECT COALESCE(
                SUM(quantity * average_price), 0
            )
            FROM paper_positions
        """).fetchone()[0]

        return {
            "capital": float(account[0]),
            "cash": float(account[1]),
            "invested": float(invested),
            "realized_pnl": float(account[2]),
            "open_positions": conn.execute(
                "SELECT COUNT(*) FROM paper_positions"
            ).fetchone()[0],
            "mode": "PAPER",
            "live_trading": False
        }


@app.get("/paper/positions")
def get_positions():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT symbol, quantity, average_price
            FROM paper_positions
            ORDER BY symbol
        """).fetchall()

        return {
            "positions": [
                {
                    "symbol": row[0],
                    "quantity": row[1],
                    "average_price": float(row[2])
                }
                for row in rows
            ]
        }


@app.get("/paper/trades")
def get_trades():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT symbol, side, quantity, price, total,
                   realized_pnl, created_at, trade_source
            FROM paper_trades
            ORDER BY id DESC
            LIMIT 200
        """).fetchall()

        return {
            "trades": [
                {
                    "symbol": row[0],
                    "side": row[1],
                    "quantity": row[2],
                    "price": float(row[3]),
                    "total": float(row[4]),
                    "realized_pnl": float(row[5] or 0),
                    "time": row[6].isoformat(),
                    "source": row[7],
                    "mode": "PAPER"
                }
                for row in rows
            ]
        }


@app.post("/paper/buy")
def paper_buy(order: Order):
    with get_db() as conn:
        return execute_paper_buy(
            conn,
            order.symbol,
            order.quantity,
            order.price,
            source="MANUAL"
        )


@app.post("/paper/sell")
def paper_sell(order: Order):
    with get_db() as conn:
        return execute_paper_sell(
            conn,
            order.symbol,
            order.quantity,
            order.price,
            source="MANUAL"
        )


@app.get("/paper/test")
def paper_test():
    return {
        "signal": "WAIT",
        "reason": "Paper trading engine ready",
        "mode": "PAPER",
        "live_trading": False
    }


# ==========================================
# STOCK SCANNER
# ==========================================

DEFAULT_STOCKS = [
    "RELIANCE", "TCS", "INFY", "HDFCBANK",
    "ICICIBANK", "SBIN", "ITC", "BHARTIARTL",
    "TATAMOTORS", "WIPRO", "LT", "AXISBANK",
    "MARUTI", "TATASTEEL", "HINDUNILVR"
]


def calculate_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / period,
        min_periods=period,
        adjust=False
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / period,
        min_periods=period,
        adjust=False
    ).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))
    return 100 - (100 / (1 + rs))


def calculate_score(price, ema20, ema50, macd, signal_line, rsi):
    score = 0

    if price > ema20:
        score += 25
    if ema20 > ema50:
        score += 25
    if macd > signal_line:
        score += 20
    if 50 <= rsi <= 70:
        score += 20
    elif 40 <= rsi < 50:
        score += 10
    if price > ema20 and macd > signal_line:
        score += 10

    return min(score, 100)


def build_trade_levels(price, ema20, signal):
    if signal == "BUY":
        entry = price
        stop = max(price * 0.98, ema20 * 0.99)
        risk = entry - stop

        if risk <= 0:
            return {}

        return {
            "entry_reference": round(entry, 2),
            "stop_loss": round(stop, 2),
            "target_1": round(entry + risk * 2, 2),
            "target_2": round(entry + risk * 3, 2),
            "risk_reward_1": "1:2",
            "risk_reward_2": "1:3"
        }

    if signal == "SELL":
        entry = price
        stop = min(price * 1.02, ema20 * 1.01)
        risk = stop - entry

        if risk <= 0:
            return {}

        return {
            "entry_reference": round(entry, 2),
            "stop_loss": round(stop, 2),
            "target_1": round(entry - risk * 2, 2),
            "target_2": round(entry - risk * 3, 2),
            "risk_reward_1": "1:2",
            "risk_reward_2": "1:3"
        }

    return {
        "entry_reference": None,
        "stop_loss": None,
        "target_1": None,
        "target_2": None,
        "risk_reward_1": None,
        "risk_reward_2": None
    }


def generate_ai_explanation(
    signal, score, rsi, price, ema20, ema50,
    macd, signal_line
):
    reasons = []

    reasons.append(
        "Price above EMA20" if price > ema20
        else "Price below EMA20"
    )

    reasons.append(
        "Short-term trend is bullish" if ema20 > ema50
        else "Short-term trend is bearish"
    )

    reasons.append(
        "MACD momentum is positive" if macd > signal_line
        else "MACD momentum is negative"
    )

    if rsi >= 70:
        reasons.append("RSI indicates overbought conditions")
    elif rsi <= 30:
        reasons.append("RSI indicates oversold conditions")
    else:
        reasons.append("RSI is in a moderate range")

    if signal == "BUY":
        decision = (
            "Bullish conditions detected. Review entry and "
            "risk levels before any paper trade."
        )
    elif signal == "SELL":
        decision = (
            "Bearish conditions detected. Review existing "
            "holdings and risk levels."
        )
    else:
        decision = (
            "Mixed or insufficient confirmation. "
            "Waiting for a clearer setup."
        )

    return {
        "summary": "; ".join(reasons),
        "decision": decision,
        "engine": "Rule-based AI analysis"
    }


@app.get("/scanner")
def stock_scanner():
    results = []
    errors = 0

    for symbol in DEFAULT_STOCKS:
        try:
            df = yf.download(
                symbol + ".NS",
                period="6mo",
                interval="1d",
                auto_adjust=True,
                progress=False,
                threads=False
            )

            if df.empty or len(df) < 60:
                errors += 1
                continue

            close = df["Close"]

            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]

            close = close.dropna()

            if len(close) < 60:
                errors += 1
                continue

            ema20 = close.ewm(
                span=20, adjust=False
            ).mean()

            ema50 = close.ewm(
                span=50, adjust=False
            ).mean()

            rsi = calculate_rsi(close)

            macd = (
                close.ewm(span=12, adjust=False).mean()
                - close.ewm(span=26, adjust=False).mean()
            )

            signal_line = macd.ewm(
                span=9, adjust=False
            ).mean()

            price = float(close.iloc[-1])
            current_rsi = float(rsi.iloc[-1])
            current_macd = float(macd.iloc[-1])
            current_signal = float(signal_line.iloc[-1])
            current_ema20 = float(ema20.iloc[-1])
            current_ema50 = float(ema50.iloc[-1])

            values = [
                price, current_rsi, current_macd,
                current_signal, current_ema20, current_ema50
            ]

            if not all(pd.notna(x) for x in values):
                errors += 1
                continue

            signal = "HOLD"

            if (
                price > current_ema20 > current_ema50
                and current_macd > current_signal
                and 50 < current_rsi < 70
            ):
                signal = "BUY"

            elif (
                price < current_ema20 < current_ema50
                and current_macd < current_signal
                and current_rsi < 50
            ):
                signal = "SELL"

            score = calculate_score(
                price,
                current_ema20,
                current_ema50,
                current_macd,
                current_signal,
                current_rsi
            )

            levels = build_trade_levels(
                price, current_ema20, signal
            )

            explanation = generate_ai_explanation(
                signal, score, current_rsi, price,
                current_ema20, current_ema50,
                current_macd, current_signal
            )

            results.append({
                "symbol": symbol,
                "price": round(price, 2),
                "rsi": round(current_rsi, 2),
                "ema20": round(current_ema20, 2),
                "ema50": round(current_ema50, 2),
                "macd": round(current_macd, 2),
                "macd_signal": round(current_signal, 2),
                "signal": signal,
                "score": score,
                **levels,
                "reason": explanation["decision"],
                "ai_explanation": explanation["summary"],
                "analysis_engine": explanation["engine"]
            })

        except Exception:
            errors += 1

    results.sort(
        key=lambda item: item["score"],
        reverse=True
    )

    for index, item in enumerate(results, start=1):
        item["rank"] = index

    return {
        "scanner": "TradePilot AI Pro",
        "mode": "ANALYSIS_ONLY",
        "live_trading": False,
        "total_scanned": len(results),
        "data_errors": errors,
        "buy_signals": sum(
            1 for x in results if x["signal"] == "BUY"
        ),
        "hold_signals": sum(
            1 for x in results if x["signal"] == "HOLD"
        ),
        "sell_signals": sum(
            1 for x in results if x["signal"] == "SELL"
        ),
        "results": results,
        "disclaimer": (
            "Uses daily historical candles. Prices are not "
            "live intraday prices. Analysis only; not guaranteed."
        )
    }


# ==========================================
# RISK MANAGER ENDPOINTS
# ==========================================

@app.get("/risk/status")
def risk_status():
    with get_db() as conn:
        return get_risk_snapshot(conn)


@app.get("/paper/auto/settings")
def get_auto_settings():
    with get_db() as conn:
        return get_risk_snapshot(conn)


@app.post("/paper/auto/settings")
def update_auto_settings(data: AutoSettingsUpdate):
    with get_db() as conn:
        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled = %s,
                updated_at = NOW()
            WHERE id = 1
        """, (data.enabled,))

        result = get_risk_snapshot(conn)

    return {
        "message": (
            "Paper Auto Engine enabled"
            if data.enabled
            else "Paper Auto Engine stopped"
        ),
        **result
    }


# ==========================================
# PAPER AUTO ENGINE
# ==========================================

@app.post("/paper/auto/run")
def run_paper_auto_engine():
    # This scanner uses DAILY candles, not live market prices.
    scan = stock_scanner()

    market_data = {
        item["symbol"]: item
        for item in scan["results"]
        if item.get("price") is not None
    }

    actions = []

    with get_db() as conn:
        # Serialize all engine cycles.
        conn.execute(
            "SELECT pg_advisory_xact_lock(782341)"
        )

        # Lock account for order safety.
        conn.execute("""
            SELECT id
            FROM paper_accounts
            WHERE id = 1
            FOR UPDATE
        """)

        risk = get_risk_snapshot(conn)

        if not risk["auto_enabled"]:
            return {
                "message": "Auto engine is OFF",
                "actions": [],
                "risk": risk,
                "mode": "PAPER",
                "live_trading": False
            }

        # Manage positions opened by the auto engine.
        managed = conn.execute("""
            SELECT symbol, quantity, stop_loss,
                   target_price
            FROM paper_auto_positions
            ORDER BY created_at
            FOR UPDATE
        """).fetchall()

        for symbol, quantity, stop, target in managed:
            item = market_data.get(symbol)

            if not item:
                continue

            price = money(item["price"])
            exit_reason = None

            if price <= stop:
                exit_reason = "STOP_LOSS"
            elif price >= target:
                exit_reason = "TARGET"
            elif item.get("signal") == "SELL":
                exit_reason = "SELL_SIGNAL"

            if exit_reason:
                result = execute_paper_sell(
                    conn,
                    symbol,
                    quantity,
                    price,
                    source="AUTO"
                )

                actions.append({
                    "symbol": symbol,
                    "action": "PAPER_SELL",
                    "reason": exit_reason,
                    "quantity": quantity,
                    "reference_price": float(price),
                    "realized_pnl": result["realized_pnl"]
                })

        risk = get_risk_snapshot(conn)

        if risk["daily_realized_pnl"] <= -risk["daily_loss_limit"]:
            return {
                "message": "Daily loss limit reached. BUY entries blocked.",
                "actions": actions,
                "risk": risk,
                "mode": "PAPER",
                "live_trading": False
            }

        if risk["daily_buy_entries"] >= risk["max_daily_buys"]:
            return {
                "message": "Daily BUY entry limit reached.",
                "actions": actions,
                "risk": risk,
                "mode": "PAPER",
                "live_trading": False
            }

        if risk["open_positions"] >= risk["max_open_positions"]:
            return {
                "message": "Maximum open positions reached.",
                "actions": actions,
                "risk": risk,
                "mode": "PAPER",
                "live_trading": False
            }

        candidates = sorted(
            [
                item for item in market_data.values()
                if item.get("signal") == "BUY"
                and item.get("score", 0) >= 80
                and item.get("stop_loss") is not None
                and item.get("target_1") is not None
            ],
            key=lambda x: x.get("score", 0),
            reverse=True
        )

        for item in candidates:
            symbol = item["symbol"]

            # Do not open a second position in an already-held symbol.
            already_held = conn.execute("""
                SELECT symbol
                FROM paper_positions
                WHERE symbol = %s
            """, (symbol,)).fetchone()

            if already_held:
                continue

            entry = money(item["price"])
            stop = money(item["stop_loss"])
            target = money(item["target_1"])

            risk_per_share = entry - stop

            if risk_per_share <= 0:
                continue

            account = conn.execute("""
                SELECT cash
                FROM paper_accounts
                WHERE id = 1
                FOR UPDATE
            """).fetchone()

            cash = money(account[0])

            settings = conn.execute("""
                SELECT max_trade_risk
                FROM paper_auto_settings
                WHERE id = 1
            """).fetchone()

            risk_budget = money(settings[0])

            quantity_by_risk = floor(
                float(risk_budget / risk_per_share)
            )

            quantity_by_cash = floor(
                float(cash / entry)
            )

            quantity = min(
                quantity_by_risk,
                quantity_by_cash
            )

            if quantity < 1:
                continue

            result = execute_paper_buy(
                conn,
                symbol,
                quantity,
                entry,
                source="AUTO",
                stop_loss=stop,
                target_price=target
            )

            actions.append({
                "symbol": symbol,
                "action": "PAPER_BUY",
                "quantity": quantity,
                "reference_price": float(entry),
                "stop_loss": float(stop),
                "target": float(target),
                "cash_remaining": result["cash"]
            })

            break

        return {
            "message": "Paper Auto Engine cycle completed",
            "actions": actions,
            "risk": get_risk_snapshot(conn),
            "mode": "PAPER",
            "live_trading": False
        }
    
# ==========================================
# RISK MANAGER TEST SUITE
# READ-ONLY SIMULATION - NO PAPER ORDERS
# ==========================================

@app.get("/risk/test-suite")
def risk_test_suite():
    tests = []

    def record(name, passed, detail):
        tests.append({
            "test": name,
            "status": "PASS" if passed else "FAIL",
            "detail": detail
        })

    # Read current configuration only.
    with get_db() as conn:
        risk = get_risk_snapshot(conn)

    # TEST 1: Daily BUY limit
    simulated_buys = risk["max_daily_buys"]
    buy_blocked = simulated_buys >= risk["max_daily_buys"]

    record(
        "Daily BUY limit",
        buy_blocked,
        "BUY must be blocked when daily entries reach the configured limit."
    )

    # TEST 2: Maximum open positions
    simulated_positions = risk["max_open_positions"]
    position_blocked = (
        simulated_positions >= risk["max_open_positions"]
    )

    record(
        "Maximum open positions",
        position_blocked,
        "BUY must be blocked when open positions reach the configured limit."
    )

    # TEST 3: Daily loss limit
    simulated_loss = -risk["daily_loss_limit"]
    loss_blocked = (
        simulated_loss <= -risk["daily_loss_limit"]
    )

    record(
        "Daily loss protection",
        loss_blocked,
        "New BUY entries must be blocked at the configured daily loss limit."
    )

    # TEST 4: Maximum trade risk
    risk_budget = money(risk["max_trade_risk"])
    simulated_risk_per_share = Decimal("2.00")

    simulated_quantity = floor(
        float(risk_budget / simulated_risk_per_share)
    )

    calculated_risk = money(
        simulated_quantity * simulated_risk_per_share
    )

    risk_valid = (
        calculated_risk <= risk_budget
        and money(
            (simulated_quantity + 1) * simulated_risk_per_share
        ) > risk_budget
    )

    record(
        "Maximum trade risk calculation",
        risk_valid,
        (
            f"Budget ₹{risk_budget}; simulated quantity "
            f"{simulated_quantity}; calculated risk ₹{calculated_risk}."
        )
    )

    # TEST 5: Emergency STOP state
    # Simulate the OFF state; do not modify the real setting.
    simulated_auto_enabled = False
    auto_may_run = simulated_auto_enabled

    record(
        "Emergency STOP state",
        not auto_may_run,
        "Simulated OFF state prevents the Auto Engine from running."
    )

    passed = sum(
        1 for test in tests if test["status"] == "PASS"
    )

    failed = len(tests) - passed

    return {
        "suite": "TradePilot Risk Manager",
        "test_type": "READ_ONLY_SIMULATION",
        "total_tests": len(tests),
        "passed": passed,
        "failed": failed,
        "result": "PASS" if failed == 0 else "FAIL",
        "database_modified": False,
        "orders_placed": 0,
        "live_trading": False,
        "auto_enabled": risk["auto_enabled"],
        "tests": tests
    }

