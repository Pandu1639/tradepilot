
import os
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

app = FastAPI(title="TradePilot AI")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

DATABASE_URL = os.getenv("DATABASE_URL")
INITIAL_CAPITAL = Decimal("1000.00")


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL)


def initialize_db():
    with get_db() as conn:
        conn.execute("""
            INSERT INTO paper_accounts
                (id, initial_capital, cash, realized_pnl)
            VALUES (1, 1000, 1000, 0)
            ON CONFLICT (id) DO NOTHING
        """)


@app.on_event("startup")
def startup():
    initialize_db()


class Order(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    quantity: int = Field(gt=0, le=100000)
    price: Decimal = Field(gt=0, le=10000000)


@app.get("/")
def home():
    return {"app": "TradePilot AI", "status": "running"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/paper/status")
def paper_status():
    with get_db() as conn:
        account = conn.execute("""
            SELECT initial_capital, cash, realized_pnl
            FROM paper_accounts WHERE id = 1
        """).fetchone()

        if not account:
            raise HTTPException(500, "Paper account not initialized")

        invested = conn.execute("""
            SELECT COALESCE(SUM(quantity * average_price), 0)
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
            FROM paper_positions ORDER BY symbol
        """).fetchall()

        return {
            "positions": [
                {
                    "symbol": r[0],
                    "quantity": r[1],
                    "average_price": float(r[2])
                }
                for r in rows
            ]
        }


@app.get("/paper/trades")
def get_trades():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT symbol, side, quantity, price, total,
                   realized_pnl, created_at
            FROM paper_trades
            ORDER BY id DESC LIMIT 200
        """).fetchall()

        return {
            "trades": [
                {
                    "symbol": r[0],
                    "side": r[1],
                    "quantity": r[2],
                    "price": float(r[3]),
                    "total": float(r[4]),
                    "realized_pnl": float(r[5] or 0),
                    "time": r[6].isoformat(),
                    "mode": "PAPER"
                }
                for r in rows
            ]
        }


@app.post("/paper/buy")
def paper_buy(order: Order):
    symbol = order.symbol.strip().upper()

    if not symbol:
        raise HTTPException(400, "Invalid symbol")

    cost = order.quantity * order.price

    with get_db() as conn:
        account = conn.execute("""
            SELECT cash FROM paper_accounts
            WHERE id = 1 FOR UPDATE
        """).fetchone()

        if not account:
            raise HTTPException(500, "Paper account not initialized")

        cash = account[0]

        if cost > cash:
            raise HTTPException(400, "Insufficient virtual cash")

        old = conn.execute("""
            SELECT quantity, average_price
            FROM paper_positions
            WHERE symbol = %s FOR UPDATE
        """, (symbol,)).fetchone()

        if old:
            old_qty, old_avg = old
            new_qty = old_qty + order.quantity
            new_avg = (
                old_qty * old_avg + cost
            ) / new_qty

            conn.execute("""
                UPDATE paper_positions
                SET quantity = %s, average_price = %s,
                    updated_at = NOW()
                WHERE symbol = %s
            """, (new_qty, new_avg, symbol))
        else:
            new_qty = order.quantity
            new_avg = order.price

            conn.execute("""
                INSERT INTO paper_positions
                    (symbol, quantity, average_price)
                VALUES (%s, %s, %s)
            """, (symbol, new_qty, new_avg))

        new_cash = cash - cost

        conn.execute("""
            UPDATE paper_accounts
            SET cash = %s, updated_at = NOW()
            WHERE id = 1
        """, (new_cash,))

        conn.execute("""
            INSERT INTO paper_trades
                (symbol, side, quantity, price, total)
            VALUES (%s, 'BUY', %s, %s, %s)
        """, (symbol, order.quantity, order.price, cost))

        return {
            "message": "Paper BUY successful",
            "symbol": symbol,
            "quantity": order.quantity,
            "price": float(order.price),
            "cash": float(new_cash),
            "mode": "PAPER"
        }


@app.post("/paper/sell")
def paper_sell(order: Order):
    symbol = order.symbol.strip().upper()

    with get_db() as conn:
        account = conn.execute("""
            SELECT cash, realized_pnl
            FROM paper_accounts
            WHERE id = 1 FOR UPDATE
        """).fetchone()

        if not account:
            raise HTTPException(500, "Paper account not initialized")

        position = conn.execute("""
            SELECT quantity, average_price
            FROM paper_positions
            WHERE symbol = %s FOR UPDATE
        """, (symbol,)).fetchone()

        if not position or order.quantity > position[0]:
            raise HTTPException(400, "Insufficient virtual shares")

        old_qty, average_price = position
        proceeds = order.quantity * order.price
        profit = (order.price - average_price) * order.quantity

        new_cash = account[0] + proceeds
        new_pnl = account[1] + profit
        remaining = old_qty - order.quantity

        if remaining == 0:
            conn.execute("""
                DELETE FROM paper_positions WHERE symbol = %s
            """, (symbol,))
        else:
            conn.execute("""
                UPDATE paper_positions
                SET quantity = %s, updated_at = NOW()
                WHERE symbol = %s
            """, (remaining, symbol))

        conn.execute("""
            UPDATE paper_accounts
            SET cash = %s, realized_pnl = %s,
                updated_at = NOW()
            WHERE id = 1
        """, (new_cash, new_pnl))

        conn.execute("""
            INSERT INTO paper_trades
                (symbol, side, quantity, price, total, realized_pnl)
            VALUES (%s, 'SELL', %s, %s, %s, %s)
        """, (symbol, order.quantity, order.price, proceeds, profit))

        return {
            "message": "Paper SELL successful",
            "symbol": symbol,
            "quantity": order.quantity,
            "price": float(order.price),
            "realized_pnl": float(profit),
            "cash": float(new_cash),
            "mode": "PAPER"
        }


@app.get("/paper/test")
def paper_test():
    return {
        "signal": "WAIT",
        "reason": "Persistent paper trading engine ready",
        "mode": "PAPER"
    }

# ==============================
# TRADEPILOT AI STOCK SCANNER PRO
# ==============================

import yfinance as yf
import pandas as pd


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
            "target_1": round(entry + (risk * 2), 2),
            "target_2": round(entry + (risk * 3), 2),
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
            "target_1": round(entry - (risk * 2), 2),
            "target_2": round(entry - (risk * 3), 2),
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


def generate_ai_explanation(signal, score, rsi, price, ema20, ema50, macd, signal_line):
    reasons = []

    if price > ema20:
        reasons.append("Price above EMA20")
    else:
        reasons.append("Price below EMA20")

    if ema20 > ema50:
        reasons.append("Short-term trend is bullish")
    else:
        reasons.append("Short-term trend is bearish")

    if macd > signal_line:
        reasons.append("MACD momentum is positive")
    else:
        reasons.append("MACD momentum is negative")

    if rsi >= 70:
        reasons.append("RSI indicates overbought conditions")
    elif rsi <= 30:
        reasons.append("RSI indicates oversold conditions")
    else:
        reasons.append("RSI is in a moderate range")

    summary = "; ".join(reasons)

    if signal == "BUY":
        decision = "Bullish conditions detected. Review entry and risk levels before any paper trade."
    elif signal == "SELL":
        decision = "Bearish conditions detected. Review existing holdings and risk levels."
    else:
        decision = "Mixed or insufficient confirmation. Waiting for a clearer setup."

    return {
        "summary": summary,
        "decision": decision,
        "engine": "Rule-based AI analysis"
    }


@app.get("/scanner")
def stock_scanner():
    results = []
    errors = 0

    for symbol in DEFAULT_STOCKS:
        try:
            ticker = symbol + ".NS"

            df = yf.download(
                ticker,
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

            ema20 = close.ewm(span=20, adjust=False).mean()
            ema50 = close.ewm(span=50, adjust=False).mean()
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

            if not all(pd.notna(x) for x in [
                price, current_rsi, current_macd,
                current_signal, current_ema20, current_ema50
            ]):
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
                price,
                current_ema20,
                signal
            )

            explanation = generate_ai_explanation(
                signal,
                score,
                current_rsi,
                price,
                current_ema20,
                current_ema50,
                current_macd,
                current_signal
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
            continue

    # Highest scoring stocks first
    results.sort(
        key=lambda item: item["score"],
        reverse=True
    )

    for index, item in enumerate(results, start=1):
        item["rank"] = index

    buy_count = sum(1 for x in results if x["signal"] == "BUY")
    hold_count = sum(1 for x in results if x["signal"] == "HOLD")
    sell_count = sum(1 for x in results if x["signal"] == "SELL")

    return {
        "scanner": "TradePilot AI Pro",
        "mode": "ANALYSIS_ONLY",
        "live_trading": False,
        "total_scanned": len(results),
        "data_errors": errors,
        "buy_signals": buy_count,
        "hold_signals": hold_count,
        "sell_signals": sell_count,
        "results": results,
        "disclaimer": "Technical analysis estimates only. Not guaranteed trading advice. Paper testing recommended."
    }

# ==========================================
# TRADEPILOT RISK MANAGER + PAPER AUTO ENGINE
# ==========================================

from math import floor


def ensure_auto_tables():
    with get_db() as conn:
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


class AutoSettingsUpdate(BaseModel):
    enabled: bool


def get_risk_snapshot(conn):
    settings = conn.execute("""
        SELECT enabled, max_daily_buys, max_open_positions,
               daily_loss_limit, max_trade_risk
        FROM paper_auto_settings WHERE id = 1
    """).fetchone()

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
        "remaining_buy_entries": max(0, settings[1] - daily_buys),
        "mode": "PAPER",
        "live_trading": False
    }


@app.get("/risk/status")
def risk_status():
    ensure_auto_tables()
    with get_db() as conn:
        return get_risk_snapshot(conn)


@app.get("/paper/auto/settings")
def get_auto_settings():
    ensure_auto_tables()
    with get_db() as conn:
        return get_risk_snapshot(conn)


@app.post("/paper/auto/settings")
def update_auto_settings(data: AutoSettingsUpdate):
    ensure_auto_tables()
    with get_db() as conn:
        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled = %s, updated_at = NOW()
            WHERE id = 1
        """, (data.enabled,))
        result = get_risk_snapshot(conn)

    return {
        "message": "Paper Auto Engine enabled" if data.enabled
                   else "Paper Auto Engine stopped",
        **result
    }


@app.post("/paper/auto/run")
def run_paper_auto_engine():
    ensure_auto_tables()

    # Scanner uses daily historical candles, not live intraday prices.
    scan = stock_scanner()
    market_data = {
        item["symbol"]: item
        for item in scan["results"]
        if item.get("price") is not None
    }

    actions = []

    # Serialize engine runs to reduce duplicate order risk.
    with get_db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(782341)")
        risk = get_risk_snapshot(conn)

        if not risk["auto_enabled"]:
            return {
                "message": "Auto engine is OFF",
                "actions": [],
                "risk": risk
            }

        # Manage only positions opened by this auto engine.
        managed = conn.execute("""
            SELECT symbol, quantity, stop_loss, target_price
            FROM paper_auto_positions
        """).fetchall()

        for symbol, quantity, stop, target in managed:
            item = market_data.get(symbol)
            if not item:
                continue

            price = Decimal(str(item["price"]))
            exit_reason = None

            if price <= stop:
                exit_reason = "STOP_LOSS"
            elif price >= target:
                exit_reason = "TARGET"
            elif item.get("signal") == "SELL":
                exit_reason = "SELL_SIGNAL"

            if exit_reason:
                # Exit at the scanner's reported daily close reference.
                paper_sell(Order(
                    symbol=symbol,
                    quantity=quantity,
                    price=price
                ))
                conn.execute("""
                    DELETE FROM paper_auto_positions
                    WHERE symbol = %s
                """, (symbol,))
                actions.append({
                    "symbol": symbol,
                    "action": "PAPER_SELL",
                    "reason": exit_reason,
                    "reference_price": float(price)
                })

        # Refresh limits after exits.
        risk = get_risk_snapshot(conn)

        if risk["daily_realized_pnl"] <= -risk["daily_loss_limit"]:
            return {
                "message": "Daily loss limit reached. New BUY entries blocked.",
                "actions": actions,
                "risk": risk
            }

        if risk["daily_buy_entries"] >= risk["max_daily_buys"]:
            return {
                "message": "Daily BUY entry limit reached.",
                "actions": actions,
                "risk": risk
            }

        if risk["open_positions"] >= risk["max_open_positions"]:
            return {
                "message": "Maximum open positions reached.",
                "actions": actions,
                "risk": risk
            }

        # Select the highest-scoring eligible BUY signal.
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
            entry = Decimal(str(item["price"]))
            stop = Decimal(str(item["stop_loss"]))
            target = Decimal(str(item["target_1"]))
            risk_per_share = entry - stop

            if risk_per_share <= 0:
                continue

            account = conn.execute("""
                SELECT cash FROM paper_accounts
                WHERE id = 1
            """).fetchone()

            cash = Decimal(str(account[0]))
            risk_budget = Decimal(str(risk["max_trade_risk"]))

            quantity_by_risk = floor(
                float(risk_budget / risk_per_share)
            )
            quantity_by_cash = floor(float(cash / entry))
            quantity = min(quantity_by_risk, quantity_by_cash)

            if quantity < 1:
                continue

            paper_buy(Order(
                symbol=symbol,
                quantity=quantity,
                price=entry
            ))

            conn.execute("""
                INSERT INTO paper_auto_positions
                    (symbol, quantity, stop_loss, target_price, entry_price)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (symbol) DO NOTHING
            """, (symbol, quantity, stop, target, entry))

            actions.append({
                "symbol": symbol,
                "action": "PAPER_BUY",
                "quantity": quantity,
                "reference_price": float(entry),
                "stop_loss": float(stop),
                "target": float(target)
            })
            break

        return {
            "message": "Paper Auto Engine cycle completed",
            "actions": actions,
            "risk": get_risk_snapshot(conn),
            "mode": "PAPER",
            "live_trading": False
        }
