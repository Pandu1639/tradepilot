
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
# TRADEPILOT STOCK SCANNER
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


@app.get("/scanner")
def stock_scanner():
    results = []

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
                continue

            close = df["Close"]

            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]

            close = close.dropna()

            if len(close) < 60:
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

            signal = "HOLD"
            reason = "No clear trend"

            if (
                price > current_ema20 > current_ema50
                and current_macd > current_signal
                and 50 < current_rsi < 70
            ):
                signal = "BUY"
                reason = "Bullish EMA, MACD and RSI confirmation"

            elif (
                price < current_ema20 < current_ema50
                and current_macd < current_signal
                and current_rsi < 50
            ):
                signal = "SELL"
                reason = "Bearish EMA, MACD and RSI confirmation"

            results.append({
                "symbol": symbol,
                "price": round(price, 2),
                "rsi": round(current_rsi, 2),
                "ema20": round(current_ema20, 2),
                "ema50": round(current_ema50, 2),
                "macd": round(current_macd, 2),
                "signal": signal,
                "reason": reason
            })

        except Exception as e:
            results.append({
                "symbol": symbol,
                "signal": "ERROR",
                "reason": str(e)
            })

    return {
        "scanner": "TradePilot AI",
        "mode": "ANALYSIS_ONLY",
        "total_scanned": len(results),
        "results": results
    }
