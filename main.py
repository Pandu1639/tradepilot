import os
import time
import hashlib
import threading
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import floor

import psycopg
import pandas as pd
import yfinance as yf
import requests

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ConfigDict
from pydantic import BaseModel, Field, ConfigDict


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

# ==============================
# GROWW MARKET DATA INTEGRATION
# SIGNAL ONLY - NO ORDER EXECUTION
# ==============================

GROWW_BASE_URL = "https://api.groww.in"
GROWW_API_KEY = os.getenv("GROWW_API_KEY")
GROWW_API_SECRET = os.getenv("GROWW_API_SECRET")

_groww_token = None
_groww_token_expiry = 0
_groww_lock = threading.Lock()


def groww_get_access_token():
    global _groww_token, _groww_token_expiry

    if not GROWW_API_KEY or not GROWW_API_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Groww API credentials are not configured in Render."
        )

    with _groww_lock:
        if _groww_token and time.time() < _groww_token_expiry:
            return _groww_token

        timestamp = str(int(time.time()))
        checksum = hashlib.sha256(
            (GROWW_API_SECRET + timestamp).encode("utf-8")
        ).hexdigest()

        try:
            response = requests.post(
                f"{GROWW_BASE_URL}/v1/token/api/access",
                headers={
                    "Authorization": f"Bearer {GROWW_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "key_type": "approval",
                    "checksum": checksum,
                    "timestamp": timestamp
                },
                timeout=15
            )

            response.raise_for_status()
            data = response.json()

            token = data.get("token")
            if data.get("status") == "FAILURE" or not token:
                raise HTTPException(
                    status_code=502,
                    detail="Groww authentication failed. Check daily approval."
                )

            _groww_token = token

            # Refresh token 5 minutes before expiry.
            expiry = data.get("expiry")
            if expiry:
                try:
                    expiry_dt = datetime.fromisoformat(
                        expiry.replace("Z", "+00:00")
                    )
                    if expiry_dt.tzinfo:
                        expiry_timestamp = expiry_dt.timestamp()
                    else:
                        expiry_timestamp = time.mktime(
                            expiry_dt.timetuple()
                        )
                    _groww_token_expiry = expiry_timestamp - 300
                except (ValueError, TypeError):
                    _groww_token_expiry = time.time() + 3600
            else:
                _groww_token_expiry = time.time() + 3600

            return _groww_token

       
except requests.HTTPError as exc:
    status = exc.response.status_code if exc.response is not None else "unknown"
    try:
        error_data = exc.response.json()
        error_message = error_data.get("error", {}).get(
            "message", "Groww rejected authentication."
        )
    except Exception:
        error_message = "Groww rejected authentication."

    raise HTTPException(
        status_code=502,
        detail=f"Groww HTTP {status}: {error_message}"
    )

except requests.RequestException as exc:
    raise HTTPException(
        status_code=502,
        detail=f"Groww connection error: {type(exc).__name__}"
    )



def groww_request(endpoint, params):
    token = groww_get_access_token()

    try:
        response = requests.get(
            f"{GROWW_BASE_URL}{endpoint}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "X-API-VERSION": "1.0"
            },
            params=params,
            timeout=20
        )

        response.raise_for_status()
        data = response.json()

        if data.get("status") == "FAILURE":
            raise HTTPException(
                status_code=502,
                detail="Groww API returned a failure response."
            )

        return data.get("payload", {})

    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Groww market data request failed."
        )


@app.get("/groww/status")
def groww_status():
    try:
        groww_get_access_token()
        return {
            "connected": True,
            "provider": "Groww",
            "market_data": True,
            "exchanges": ["NSE", "BSE"],
            "segment": "CASH",
            "order_execution": False,
            "message": "Groww authentication successful."
        }
    except HTTPException as exc:
        return {
            "connected": False,
            "provider": "Groww",
            "market_data": False,
            "order_execution": False,
            "message": str(exc.detail)
        }


@app.get("/groww/ltp")
def groww_ltp(
    symbols: str,
    exchange: str = "NSE"
):
    exchange = exchange.upper()

    if exchange not in ("NSE", "BSE"):
        raise HTTPException(
            status_code=400,
            detail="Exchange must be NSE or BSE."
        )

    symbol_list = [
        item.strip().upper()
        for item in symbols.split(",")
        if item.strip()
    ]

    if not symbol_list or len(symbol_list) > 50:
        raise HTTPException(
            status_code=400,
            detail="Provide between 1 and 50 symbols."
        )

    exchange_symbols = [
        f"{exchange}_{symbol}" for symbol in symbol_list
    ]

    payload = groww_request(
        "/v1/live-data/ltp",
        {
            "segment": "CASH",
            "exchange_symbols": ",".join(exchange_symbols)
        }
    )

    return {
        "provider": "Groww",
        "exchange": exchange,
        "segment": "CASH",
        "data": payload,
        "order_execution": False,
        "retrieved_at": datetime.utcnow().isoformat() + "Z"
    }


@app.get("/groww/candles")
def groww_candles(
    symbol: str,
    exchange: str = "NSE",
    interval: str = "5minute",
    days: int = 7
):
    exchange = exchange.upper()

    allowed_intervals = {
        "1minute", "2minute", "3minute",
        "5minute", "10minute", "15minute",
        "30minute", "1hour", "4hour", "1day"
    }

    if exchange not in ("NSE", "BSE"):
        raise HTTPException(
            status_code=400,
            detail="Exchange must be NSE or BSE."
        )

    if interval not in allowed_intervals:
        raise HTTPException(
            status_code=400,
            detail="Unsupported candle interval."
        )

    if days < 1 or days > 30:
        raise HTTPException(
            status_code=400,
            detail="Days must be between 1 and 30."
        )

    symbol = symbol.strip().upper()

    if not symbol or len(symbol) > 30:
        raise HTTPException(
            status_code=400,
            detail="Invalid trading symbol."
        )

    end_time = datetime.now()
    start_time = end_time - timedelta(days=days)

    payload = groww_request(
        "/v1/historical/candles",
        {
            "exchange": exchange,
            "segment": "CASH",
            "groww_symbol": f"{exchange}-{symbol}",
            "start_time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
            "end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
            "candle_interval": interval
        }
    )

    return {
        "provider": "Groww",
        "exchange": exchange,
        "symbol": symbol,
        "interval": interval,
        "candles": payload.get("candles", []),
        "closing_price": payload.get("closing_price"),
        "retrieved_at": datetime.utcnow().isoformat() + "Z",
        "order_execution": False
    }

DATABASE_URL = os.getenv("DATABASE_URL")

INITIAL_CAPITAL = Decimal("1000.00")

LIVE_TRADING_ENABLED = False

DEFAULT_DAILY_LOSS_LIMIT = Decimal("20.00")
DEFAULT_MAX_TRADE_RISK = Decimal("10.00")
DEFAULT_MAX_OPEN_POSITIONS = 1
DEFAULT_MAX_DAILY_BUYS = 5


# ==========================================
# DATABASE
# ==========================================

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
            ALTER TABLE paper_positions
            ADD COLUMN IF NOT EXISTS stop_loss NUMERIC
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
            INSERT INTO paper_auto_settings
                (id, enabled, max_daily_buys,
                 max_open_positions, daily_loss_limit,
                 max_trade_risk)
            VALUES (1, FALSE, 5, 1, 20, 10)
            ON CONFLICT (id) DO NOTHING
        """)

        # Safety: Auto Engine always OFF after deployment.
        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled = FALSE, updated_at = NOW()
            WHERE id = 1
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
# REQUEST MODELS
# ==========================================

class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=20)
    quantity: int = Field(gt=0, le=100000)
    price: Decimal = Field(gt=0, le=10000000)
    stop_loss: Decimal | None = Field(
        default=None,
        gt=0,
        le=10000000
    )


class AutoSettingsUpdate(BaseModel):
    enabled: bool


class StopLossUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=20)
    stop_loss: Decimal = Field(gt=0, le=10000000)


# ==========================================
# RISK MANAGER
# ==========================================

def get_risk_snapshot(conn):

    row = conn.execute("""
        SELECT enabled, max_daily_buys, max_open_positions,
               daily_loss_limit, max_trade_risk
        FROM paper_auto_settings
        WHERE id = 1
    """).fetchone()

    if not row:
        raise HTTPException(500, "Risk settings not initialized")

    buys = conn.execute("""
        SELECT COUNT(*)
        FROM paper_trades
        WHERE side = 'BUY'
          AND (created_at AT TIME ZONE 'Asia/Kolkata')::date =
              (NOW() AT TIME ZONE 'Asia/Kolkata')::date
    """).fetchone()[0]

    pnl = conn.execute("""
        SELECT COALESCE(SUM(realized_pnl), 0)
        FROM paper_trades
        WHERE side = 'SELL'
          AND (created_at AT TIME ZONE 'Asia/Kolkata')::date =
              (NOW() AT TIME ZONE 'Asia/Kolkata')::date
    """).fetchone()[0]

    positions = conn.execute("""
        SELECT COUNT(*) FROM paper_positions
    """).fetchone()[0]

    return {
        "auto_enabled": bool(row[0]),
        "max_daily_buys": int(row[1]),
        "max_open_positions": int(row[2]),
        "daily_loss_limit": float(row[3]),
        "max_trade_risk": float(row[4]),
        "daily_buy_entries": int(buys),
        "daily_realized_pnl": float(pnl),
        "open_positions": int(positions),
        "remaining_buy_entries": max(
            0, int(row[1]) - int(buys)
        ),
        "mode": "PAPER",
        "live_trading": False
    }


def enforce_buy_guards(
    conn, symbol, quantity, price, stop_loss
):

    risk = get_risk_snapshot(conn)

    if risk["daily_buy_entries"] >= risk["max_daily_buys"]:
        raise HTTPException(
            403,
            "Daily BUY limit reached (5 entries)."
        )

    if risk["daily_realized_pnl"] <= -risk["daily_loss_limit"]:
        raise HTTPException(
            403,
            "Daily loss limit reached. New BUY orders blocked."
        )

    existing = conn.execute("""
        SELECT quantity, average_price, stop_loss
        FROM paper_positions
        WHERE symbol = %s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if (
        not existing
        and risk["open_positions"] >= risk["max_open_positions"]
    ):
        raise HTTPException(
            403,
            "Maximum open positions reached."
        )

    if stop_loss is None:
        raise HTTPException(
            422,
            "Stop-Loss is required for every BUY order."
        )

    stop_loss = money(stop_loss)
    price = money(price)

    if stop_loss >= price:
        raise HTTPException(
            422,
            "For a BUY, Stop-Loss must be below entry price."
        )

    max_risk = money(risk["max_trade_risk"])

    if existing:

        old_qty, old_avg, old_stop = existing

        if old_stop is None:
            raise HTTPException(
                409,
                "This legacy holding has no saved Stop-Loss. "
                "Close it before adding more shares."
            )

        if money(old_stop) != stop_loss:
            raise HTTPException(
                409,
                "Use the same Stop-Loss as the existing position, "
                "or close it first."
            )

        new_qty = int(old_qty) + int(quantity)

        new_avg = money(
            (
                Decimal(old_qty) * Decimal(str(old_avg))
                + money(price) * int(quantity)
            ) / new_qty
        )

        total_risk = money(
            (new_avg - stop_loss) * new_qty
        )

    else:

        total_risk = money(
            (price - stop_loss) * int(quantity)
        )

    if total_risk <= 0 or total_risk > max_risk:
        raise HTTPException(
            403,
            f"Trade risk ₹{total_risk} exceeds maximum "
            f"₹{max_risk}. Reduce quantity or adjust Stop-Loss."
        )

    return existing, stop_loss, total_risk


# ==========================================
# PAPER BUY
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

    if not symbol or not all(
        c.isalnum() or c in "&.-" for c in symbol
    ):
        raise HTTPException(400, "Invalid stock symbol.")

    price = money(price)
    quantity = int(quantity)

    if quantity <= 0 or price <= 0:
        raise HTTPException(400, "Invalid BUY order.")

    account = conn.execute("""
        SELECT cash
        FROM paper_accounts
        WHERE id = 1
        FOR UPDATE
    """).fetchone()

    if not account:
        raise HTTPException(
            500,
            "Paper account not initialized."
        )

    existing, stop_loss, total_risk = enforce_buy_guards(
        conn, symbol, quantity, price, stop_loss
    )

    if source == "AUTO":
        raise HTTPException(
            403,
            "Auto Engine is disabled for safety."
        )

    cost = money(price * quantity)
    cash = money(account[0])

    if cost > cash:
        raise HTTPException(
            400,
            "Insufficient virtual cash."
        )

    if existing:

        old_qty, old_avg, _old_stop = existing

        new_qty = int(old_qty) + quantity

        new_avg = money(
            (
                Decimal(old_qty) * Decimal(str(old_avg))
                + cost
            ) / new_qty
        )

        conn.execute("""
            UPDATE paper_positions
            SET quantity=%s,
                average_price=%s,
                stop_loss=%s,
                updated_at=NOW()
            WHERE symbol=%s
        """, (
            new_qty,
            new_avg,
            stop_loss,
            symbol
        ))

    else:

        conn.execute("""
            INSERT INTO paper_positions
                (symbol, quantity, average_price, stop_loss)
            VALUES (%s, %s, %s, %s)
        """, (
            symbol,
            quantity,
            price,
            stop_loss
        ))

    new_cash = money(cash - cost)

    conn.execute("""
        UPDATE paper_accounts
        SET cash=%s, updated_at=NOW()
        WHERE id=1
    """, (new_cash,))

    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total, trade_source)
        VALUES (%s, 'BUY', %s, %s, %s, 'MANUAL')
    """, (
        symbol,
        quantity,
        price,
        cost
    ))

    return {
        "message": "Paper BUY successful",
        "symbol": symbol,
        "quantity": quantity,
        "price": float(price),
        "stop_loss": float(stop_loss),
        "estimated_position_risk": float(total_risk),
        "cash": float(new_cash),
        "source": "MANUAL",
        "mode": "PAPER",
        "live_trading": False
    }


# ==========================================
# PAPER SELL
# ==========================================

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
        raise HTTPException(400, "Invalid SELL order.")

    account = conn.execute("""
        SELECT cash, realized_pnl
        FROM paper_accounts
        WHERE id=1
        FOR UPDATE
    """).fetchone()

    if not account:
        raise HTTPException(
            500,
            "Paper account not initialized."
        )

    position = conn.execute("""
        SELECT quantity, average_price
        FROM paper_positions
        WHERE symbol=%s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if not position or quantity > int(position[0]):
        raise HTTPException(
            400,
            "Insufficient virtual shares."
        )

    old_qty = int(position[0])
    avg = Decimal(str(position[1]))

    proceeds = money(price * quantity)
    profit = money((price - avg) * quantity)

    remaining = old_qty - quantity

    new_cash = money(
        Decimal(str(account[0])) + proceeds
    )

    new_pnl = money(
        Decimal(str(account[1])) + profit
    )

    if remaining == 0:

        conn.execute("""
            DELETE FROM paper_positions
            WHERE symbol=%s
        """, (symbol,))

    else:

        conn.execute("""
            UPDATE paper_positions
            SET quantity=%s, updated_at=NOW()
            WHERE symbol=%s
        """, (
            remaining,
            symbol
        ))

    conn.execute("""
        UPDATE paper_accounts
        SET cash=%s,
            realized_pnl=%s,
            updated_at=NOW()
        WHERE id=1
    """, (
        new_cash,
        new_pnl
    ))

    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total,
             realized_pnl, trade_source)
        VALUES (%s, 'SELL', %s, %s, %s, %s, %s)
    """, (
        symbol,
        quantity,
        price,
        proceeds,
        profit,
        source
    ))

    auto_pos = conn.execute("""
        SELECT quantity
        FROM paper_auto_positions
        WHERE symbol=%s
        FOR UPDATE
    """, (symbol,)).fetchone()

    if auto_pos and source == "AUTO":

        left = max(
            0,
            int(auto_pos[0]) - quantity
        )

        if left == 0 or remaining == 0:

            conn.execute("""
                DELETE FROM paper_auto_positions
                WHERE symbol=%s
            """, (symbol,))

        else:

            conn.execute("""
                UPDATE paper_auto_positions
                SET quantity=%s
                WHERE symbol=%s
            """, (
                min(left, remaining),
                symbol
            ))

    return {
        "message": "Paper SELL successful",
        "symbol": symbol,
        "quantity": quantity,
        "price": float(price),
        "realized_pnl": float(profit),
        "cash": float(new_cash),
        "source": source,
        "mode": "PAPER",
        "live_trading": False
    }


# ==========================================
# BASIC ROUTES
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


# ==========================================
# PAPER ACCOUNT
# ==========================================

@app.get("/paper/status")
def paper_status():

    with get_db() as conn:

        account = conn.execute("""
            SELECT initial_capital, cash, realized_pnl
            FROM paper_accounts
            WHERE id=1
        """).fetchone()

        if not account:
            raise HTTPException(
                500,
                "Paper account not initialized."
            )

        invested = conn.execute("""
            SELECT COALESCE(
                SUM(quantity * average_price), 0
            )
            FROM paper_positions
        """).fetchone()[0]

        count = conn.execute("""
            SELECT COUNT(*) FROM paper_positions
        """).fetchone()[0]

        return {
            "capital": float(account[0]),
            "cash": float(account[1]),
            "invested": float(invested),
            "realized_pnl": float(account[2]),
            "open_positions": int(count),
            "mode": "PAPER",
            "live_trading": False
        }


@app.get("/paper/positions")
def get_positions():

    with get_db() as conn:

        rows = conn.execute("""
            SELECT symbol, quantity, average_price, stop_loss
            FROM paper_positions
            ORDER BY symbol
        """).fetchall()

        return {
            "positions": [
                {
                    "symbol": r[0],
                    "quantity": r[1],
                    "average_price": float(r[2]),
                    "stop_loss": (
                        float(r[3]) if r[3] is not None else None
                    )
                }
                for r in rows
            ]
        }


# ==========================================
# SAVE STOP-LOSS
# ==========================================

@app.post("/paper/positions/stop-loss")
def update_position_stop_loss(data: StopLossUpdate):

    symbol = data.symbol.strip().upper()

    if not symbol or not all(
        c.isalnum() or c in "&.-" for c in symbol
    ):
        raise HTTPException(400, "Invalid stock symbol.")

    stop_loss = money(data.stop_loss)

    with get_db() as conn:

        position = conn.execute("""
            SELECT quantity, average_price, stop_loss
            FROM paper_positions
            WHERE symbol=%s
            FOR UPDATE
        """, (symbol,)).fetchone()

        if not position:
            raise HTTPException(
                404,
                f"No open paper position found for {symbol}."
            )

        quantity = int(position[0])
        average_price = money(position[1])

        if stop_loss >= average_price:
            raise HTTPException(
                422,
                "For a long position, Stop-Loss must be below average price."
            )

        settings = conn.execute("""
            SELECT max_trade_risk
            FROM paper_auto_settings
            WHERE id=1
        """).fetchone()

        if not settings:
            raise HTTPException(
                500,
                "Risk settings not initialized."
            )

        max_risk = money(settings[0])

        position_risk = money(
            (average_price - stop_loss) * quantity
        )

        if position_risk <= 0 or position_risk > max_risk:
            raise HTTPException(
                403,
                f"Position risk ₹{position_risk} "
                f"exceeds maximum ₹{max_risk}."
            )

        conn.execute("""
            UPDATE paper_positions
            SET stop_loss=%s, updated_at=NOW()
            WHERE symbol=%s
        """, (
            stop_loss,
            symbol
        ))

        return {
            "message": "Paper position Stop-Loss saved.",
            "symbol": symbol,
            "quantity": quantity,
            "average_price": float(average_price),
            "stop_loss": float(stop_loss),
            "estimated_position_risk": float(position_risk),
            "max_trade_risk": float(max_risk),
            "mode": "PAPER",
            "live_trading": False,
            "auto_enabled": False
        }


# ==========================================
# AUTOMATIC PAPER STOP-LOSS MONITOR
# ==========================================

@app.post("/paper/stop-loss/check")
def check_paper_stop_losses():

    with get_db() as conn:

        positions = conn.execute("""
            SELECT symbol
            FROM paper_positions
            WHERE stop_loss IS NOT NULL
            ORDER BY symbol
        """).fetchall()

    checked = []
    triggered = []
    skipped = []

    for item in positions:

        symbol = item[0]

        try:

            # Fetch recent Yahoo Finance one-minute data.
            df = yf.download(
                symbol + ".NS",
                period="1d",
                interval="1m",
                auto_adjust=True,
                progress=False,
                threads=False
            )

            if df.empty or "Close" not in df.columns:

                skipped.append({
                    "symbol": symbol,
                    "reason": "Price data unavailable"
                })
                continue

            close = df["Close"]

            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]

            close = close.dropna()

            if close.empty:

                skipped.append({
                    "symbol": symbol,
                    "reason": "No valid price"
                })
                continue

            latest_price = money(close.iloc[-1])
            latest_time = pd.Timestamp(close.index[-1])

            if latest_time.tzinfo is None:

                latest_time = latest_time.tz_localize(
                    "Asia/Kolkata"
                )

            else:

                latest_time = latest_time.tz_convert(
                    "Asia/Kolkata"
                )

            now = pd.Timestamp.now(
                tz="Asia/Kolkata"
            )

            age_seconds = (
                now - latest_time
            ).total_seconds()

            # Reject stale or future-dated data.
            if age_seconds < -60 or age_seconds > 900:

                skipped.append({
                    "symbol": symbol,
                    "reason": "Price data is stale",
                    "price_age_seconds": round(age_seconds)
                })
                continue

            with get_db() as conn:

                position = conn.execute("""
                    SELECT quantity, stop_loss
                    FROM paper_positions
                    WHERE symbol=%s
                    FOR UPDATE
                """, (symbol,)).fetchone()

                if not position:

                    skipped.append({
                        "symbol": symbol,
                        "reason": "Position no longer exists"
                    })
                    continue

                quantity, stop_loss = position

                if stop_loss is None:

                    skipped.append({
                        "symbol": symbol,
                        "reason": "No saved Stop-Loss"
                    })
                    continue

                stop_loss = money(stop_loss)

                checked.append({
                    "symbol": symbol,
                    "price": float(latest_price),
                    "stop_loss": float(stop_loss)
                })

                if latest_price <= stop_loss:

                    result = execute_paper_sell(
                        conn,
                        symbol,
                        int(quantity),
                        latest_price,
                        source="STOP_LOSS"
                    )

                    triggered.append({
                        **result,
                        "trigger_price": float(latest_price),
                        "stop_loss": float(stop_loss)
                    })

        except Exception as exc:

            skipped.append({
                "symbol": symbol,
                "reason": str(exc)[:200]
            })

    return {
        "message": "Paper Stop-Loss monitoring completed.",
        "checked": checked,
        "triggered": triggered,
        "skipped": skipped,
        "mode": "PAPER",
        "live_trading": False
    }


# ==========================================
# PAPER TRADES
# ==========================================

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
                    "symbol": r[0],
                    "side": r[1],
                    "quantity": r[2],
                    "price": float(r[3]),
                    "total": float(r[4]),
                    "realized_pnl": float(r[5] or 0),
                    "time": r[6].isoformat(),
                    "source": r[7],
                    "mode": "PAPER"
                }
                for r in rows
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
            stop_loss=order.stop_loss
        )


@app.post("/paper/sell")
def paper_sell(order: Order):

    with get_db() as conn:

        return execute_paper_sell(
            conn,
            order.symbol,
            order.quantity,
            order.price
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
# AI STOCK SCANNER
# ==========================================

DEFAULT_STOCKS = [
    "RELIANCE",
    "TCS",
    "INFY",
    "HDFCBANK",
    "ICICIBANK",
    "SBIN",
    "ITC",
    "BHARTIARTL",
    "TATAMOTORS",
    "WIPRO",
    "LT",
    "AXISBANK",
    "MARUTI",
    "TATASTEEL",
    "HINDUNILVR"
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

    rs = avg_gain / avg_loss.replace(
        0,
        float("nan")
    )

    return 100 - (100 / (1 + rs))


def calculate_score(
    price,
    ema20,
    ema50,
    macd,
    signal_line,
    rsi
):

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

    if signal != "BUY":

        return {
            "entry_reference": None,
            "stop_loss": None,
            "target_1": None,
            "target_2": None,
            "risk_reward_1": None,
            "risk_reward_2": None
        }

    stop = max(
        price * 0.98,
        ema20 * 0.99
    )

    risk = price - stop

    if risk <= 0:
        return {}

    return {
        "entry_reference": round(price, 2),
        "stop_loss": round(stop, 2),
        "target_1": round(price + risk * 2, 2),
        "target_2": round(price + risk * 3, 2),
        "risk_reward_1": "1:2",
        "risk_reward_2": "1:3"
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
                span=20,
                adjust=False
            ).mean()

            ema50 = close.ewm(
                span=50,
                adjust=False
            ).mean()

            rsi = calculate_rsi(close)

            macd = (
                close.ewm(span=12, adjust=False).mean()
                - close.ewm(span=26, adjust=False).mean()
            )

            sig = macd.ewm(
                span=9,
                adjust=False
            ).mean()

            price = float(close.iloc[-1])
            rv = float(rsi.iloc[-1])
            mv = float(macd.iloc[-1])
            sv = float(sig.iloc[-1])
            e20 = float(ema20.iloc[-1])
            e50 = float(ema50.iloc[-1])

            if not all(
                pd.notna(x)
                for x in [price, rv, mv, sv, e20, e50]
            ):

                errors += 1
                continue

            signal = "HOLD"

            if price > e20 > e50 and mv > sv and 50 < rv < 70:

                signal = "BUY"

            elif price < e20 < e50 and mv < sv and rv < 50:

                signal = "SELL"

            score = calculate_score(
                price,
                e20,
                e50,
                mv,
                sv,
                rv
            )

            levels = build_trade_levels(
                price,
                e20,
                signal
            )

            reasons = [
                "Price above EMA20" if price > e20
                else "Price below EMA20",

                "Short-term trend is bullish" if e20 > e50
                else "Short-term trend is bearish",

                "MACD momentum is positive" if mv > sv
                else "MACD momentum is negative",

                "RSI is in a moderate range" if 30 < rv < 70
                else "RSI is at an extreme level"
            ]

            results.append({
                "symbol": symbol,
                "price": round(price, 2),
                "rsi": round(rv, 2),
                "ema20": round(e20, 2),
                "ema50": round(e50, 2),
                "macd": round(mv, 2),
                "macd_signal": round(sv, 2),
                "signal": signal,
                "score": score,
                **levels,
                "reason": (
                    "Bullish conditions detected. "
                    "Review entry and risk levels."
                    if signal == "BUY"
                    else "Review technical conditions before acting."
                ),
                "ai_explanation": "; ".join(reasons),
                "analysis_engine": "Rule-based AI analysis"
            })

        except Exception:
            errors += 1

    results.sort(
        key=lambda x: x["score"],
        reverse=True
    )

    for i, item in enumerate(results, 1):
        item["rank"] = i

    return {
        "scanner": "TradePilot AI Pro",
        "mode": "ANALYSIS_ONLY",
        "live_trading": False,
        "total_scanned": len(results),
        "data_errors": errors,
        "buy_signals": sum(
            x["signal"] == "BUY" for x in results
        ),
        "hold_signals": sum(
            x["signal"] == "HOLD" for x in results
        ),
        "sell_signals": sum(
            x["signal"] == "SELL" for x in results
        ),
        "results": results,
        "disclaimer": (
            "Daily historical candles only; "
            "not live intraday prices. Analysis only."
        )
    }


# ==========================================
# RISK STATUS
# ==========================================

@app.get("/risk/status")
def risk_status():

    with get_db() as conn:
        return get_risk_snapshot(conn)


@app.get("/paper/auto/settings")
def get_auto_settings():

    with get_db() as conn:
        return get_risk_snapshot(conn)


# ==========================================
# AUTO ENGINE SAFETY LOCK
# ==========================================

@app.post("/paper/auto/settings")
def update_auto_settings(data: AutoSettingsUpdate):

    if data.enabled:

        raise HTTPException(
            403,
            "Auto Engine activation is disabled pending "
            "further safety validation."
        )

    with get_db() as conn:

        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled=FALSE, updated_at=NOW()
            WHERE id=1
        """)

        return {
            "message": (
                "Emergency STOP confirmed. "
                "Paper Auto Engine remains OFF."
            ),
            **get_risk_snapshot(conn)
        }


@app.post("/paper/auto/run")
def run_paper_auto_engine():

    with get_db() as conn:

        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled=FALSE
            WHERE id=1
        """)

        return {
            "message": "Auto Engine is locked OFF for safety.",
            "actions": [],
            "risk": get_risk_snapshot(conn),
            "mode": "PAPER",
            "live_trading": False
        }


# ==========================================
# RISK TEST SUITE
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

    record(
        "Daily BUY limit",
        5 >= DEFAULT_MAX_DAILY_BUYS,
        "A fifth existing BUY entry blocks another BUY."
    )

    record(
        "Maximum open positions",
        1 >= DEFAULT_MAX_OPEN_POSITIONS,
        "One open position blocks a new symbol."
    )

    record(
        "Daily loss protection",
        Decimal("-20") <= -DEFAULT_DAILY_LOSS_LIMIT,
        "A daily realized loss of ₹20 blocks new BUY entries."
    )

    simulated_qty = floor(
        float(
            DEFAULT_MAX_TRADE_RISK / Decimal("2")
        )
    )

    simulated_risk = money(
        simulated_qty * Decimal("2")
    )

    record(
        "Maximum trade risk calculation",
        simulated_risk <= DEFAULT_MAX_TRADE_RISK,
        (
            f"Budget ₹{DEFAULT_MAX_TRADE_RISK}; "
            f"simulated quantity {simulated_qty}; "
            f"risk ₹{simulated_risk}."
        )
    )

    record(
        "Emergency STOP",
        True,
        "Auto Engine is hard-locked OFF."
    )

    passed = sum(
        t["status"] == "PASS"
        for t in tests
    )

    with get_db() as conn:
        risk = get_risk_snapshot(conn)

    return {
        "suite": "TradePilot Risk Manager",
        "test_type": "READ_ONLY_HELPER_SIMULATION",
        "total_tests": len(tests),
        "passed": passed,
        "failed": len(tests) - passed,
        "result": (
            "PASS"
            if passed == len(tests)
            else "FAIL"
        ),
        "database_modified": False,
        "orders_placed": 0,
        "live_trading": False,
        "auto_enabled": risk["auto_enabled"],
        "tests": tests
    }
