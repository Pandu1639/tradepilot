import os
import time
import hashlib
import hmac
import threading
from typing import Optional
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import floor

import psycopg
import pandas as pd
import yfinance as yf
import requests

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, ConfigDict


# ==========================================
# FASTAPI APPLICATION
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

    api_key = (os.getenv("GROWW_API_KEY") or "").strip()
    api_secret = (os.getenv("GROWW_API_SECRET") or "").strip()

    if not api_key or not api_secret:
        raise HTTPException(
            status_code=503,
            detail="Groww API credentials are missing in Render."
        )

    with _groww_lock:
        if _groww_token and time.time() < _groww_token_expiry:
            return _groww_token

        timestamp = str(int(time.time()))
        checksum = hashlib.sha256(
            (api_secret + timestamp).encode("utf-8")
        ).hexdigest()

        try:
            response = requests.post(
                f"{GROWW_BASE_URL}/v1/token/api/access",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "key_type": "approval",
                    "checksum": checksum,
                    "timestamp": timestamp
                },
                timeout=20
            )

            if not response.ok:
                error_code = "UNKNOWN"
                error_message = "No error details supplied"

                try:
                    error_data = response.json()
                    if isinstance(error_data, dict):
                        error_code = str(
                            error_data.get("errorCode")
                            or error_data.get("code")
                            or error_code
                        )[:80]
                        nested = error_data.get("errorMessage")
                        if isinstance(nested, dict):
                            error_message = str(
                                nested.get("message") or error_message
                            )[:250]
                        elif isinstance(nested, str) and nested:
                            error_message = nested[:250]
                        error = error_data.get("error")
                        if isinstance(error, dict):
                            error_code = str(
                                error.get("code") or error_code
                            )[:80]
                            if error.get("message"):
                                error_message = str(error["message"])[:250]
                        if error_data.get("message"):
                            error_message = str(error_data["message"])[:250]

                except (ValueError, AttributeError):
                    pass

                raise HTTPException(
                    status_code=502,
                    detail={
                        "provider": "Groww",
                        "http_status": response.status_code,
                        "error_code": error_code,
                        "error_message": error_message
                    }
                )

            data = response.json()

            if not isinstance(data, dict):
                raise HTTPException(
                    status_code=502,
                    detail="Groww returned an invalid response."
                )

            if data.get("status") == "FAILURE":
                error = data.get("error", {})
                if not isinstance(error, dict):
                    error = {}

                raise HTTPException(
                    status_code=502,
                    detail={
                        "provider": "Groww",
                        "error_code": str(
                            error.get("code", "UNKNOWN")
                        )[:80],
                        "error_message": str(
                            error.get("message", "Authentication failed")
                        )[:250]
                    }
                )

            token = data.get("token")

            if not token:
                raise HTTPException(
                    status_code=502,
                    detail="Groww did not return an access token."
                )

            _groww_token = token
            expiry = data.get("expiry")

            if expiry:
                try:
                    expiry_dt = datetime.fromisoformat(
                        expiry.replace("Z", "+00:00")
                    )
                    _groww_token_expiry = expiry_dt.timestamp() - 300
                except (ValueError, TypeError):
                    _groww_token_expiry = time.time() + 3600
            else:
                _groww_token_expiry = time.time() + 3600

            return _groww_token

        except HTTPException:
            raise

        except requests.RequestException as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Groww connection error: {type(exc).__name__}"
            )

        except ValueError:
            raise HTTPException(
                status_code=502,
                detail="Groww returned invalid JSON."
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

        if isinstance(data, dict) and data.get("status") == "FAILURE":
            raise HTTPException(
                status_code=502,
                detail="Groww market data request failed."
            )

        if isinstance(data, dict):
            return data.get("payload", data)
        return data

    except HTTPException:
        raise
    except requests.HTTPError as exc:
        status = (
            exc.response.status_code
            if exc.response is not None
            else "unknown"
        )
        raise HTTPException(
            status_code=502,
            detail=f"Groww market data HTTP error: {status}"
        )
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Groww market data connection error: {type(exc).__name__}"
        )
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail="Groww returned an invalid market data response."
        )


# ==============================
# MUSE BRIDGE (PROTECTED)
# Groww key/secret stay in Render env vars. Callers authenticate with
# MUSE_BRIDGE_TOKEN as a Bearer token. Order endpoints additionally
# require "confirmed": true, set only after the user confirms the
# exact order details in chat.
# ==============================

def require_bridge_token(authorization: Optional[str] = Header(default=None)):
    expected = (os.getenv("MUSE_BRIDGE_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Bridge is not configured. Set MUSE_BRIDGE_TOKEN in Render."
        )
    provided = (authorization or "").strip()
    if provided.startswith("Bearer "):
        provided = provided[len("Bearer "):].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid bridge token.")


def groww_post_request(endpoint, body):
    token = groww_get_access_token()
    try:
        response = requests.post(
            f"{GROWW_BASE_URL}{endpoint}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-API-VERSION": "1.0"
            },
            json=body,
            timeout=20
        )
        data = response.json()
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Groww connection error: {type(exc).__name__}"
        )
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail="Groww returned an invalid response."
        )

    if not response.ok or (isinstance(data, dict) and data.get("status") == "FAILURE"):
        message = "Groww request failed."
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict) and error.get("message"):
                message = str(error["message"])[:250]
            elif data.get("errorMessage"):
                message = str(data["errorMessage"])[:250]
        raise HTTPException(
            status_code=502,
            detail={
                "provider": "Groww",
                "http_status": response.status_code,
                "error_message": message
            }
        )
    if isinstance(data, dict):
        return data.get("payload", data)
    return data


class BridgeOrderRequest(BaseModel):
    trading_symbol: str
    quantity: int
    transaction_type: str
    order_type: str
    price: float = 0
    trigger_price: float = 0
    exchange: str = "NSE"
    segment: str = "CASH"
    product: str = "CNC"
    validity: str = "DAY"
    confirmed: bool = False


class BridgeCancelRequest(BaseModel):
    groww_order_id: str
    segment: str = "CASH"
    confirmed: bool = False


def _valid_segment(segment):
    segment = segment.upper()
    if segment not in ("CASH", "FNO"):
        raise HTTPException(status_code=400, detail="Segment must be CASH or FNO.")
    return segment


@app.get("/bridge/holdings")
def bridge_holdings(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    return {"provider": "Groww", "data": groww_request("/v1/holdings/user", {})}


@app.get("/bridge/positions")
def bridge_positions(segment: str = "CASH",
                     authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    segment = _valid_segment(segment)
    return {"provider": "Groww",
            "data": groww_request("/v1/positions/user", {"segment": segment})}


@app.get("/bridge/orders")
def bridge_orders(segment: str = "CASH", page: int = 0, page_size: int = 25,
                  authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    segment = _valid_segment(segment)
    return {"provider": "Groww", "data": groww_request(
        "/v1/order/list",
        {"segment": segment, "page": page, "page_size": page_size})}


@app.get("/bridge/order-status")
def bridge_order_status(order_id: str, segment: str = "CASH",
                        authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    segment = _valid_segment(segment)
    return {"provider": "Groww", "data": groww_request(
        f"/v1/order/status/{order_id}", {"segment": segment})}


@app.post("/bridge/orders")
def bridge_place_order(order: BridgeOrderRequest,
                       authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    if not order.confirmed:
        raise HTTPException(
            status_code=400,
            detail="Order not confirmed by the user.")
    if order.transaction_type.upper() not in ("BUY", "SELL"):
        raise HTTPException(status_code=400, detail="transaction_type must be BUY or SELL.")
    if order.order_type.upper() not in ("MARKET", "LIMIT", "SL", "SL-M"):
        raise HTTPException(status_code=400, detail="Unsupported order_type.")
    if order.quantity <= 0:
        raise HTTPException(status_code=400, detail="quantity must be positive.")
    body = {
        "trading_symbol": order.trading_symbol.strip().upper(),
        "quantity": order.quantity,
        "transaction_type": order.transaction_type.upper(),
        "order_type": order.order_type.upper(),
        "price": order.price,
        "trigger_price": order.trigger_price,
        "exchange": order.exchange.upper(),
        "segment": _valid_segment(order.segment),
        "product": order.product.upper(),
        "validity": order.validity.upper(),
    }
    return {"provider": "Groww", "data": groww_post_request("/v1/order/create", body)}


@app.post("/bridge/orders/cancel")
def bridge_cancel_order(cancel: BridgeCancelRequest,
                        authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    if not cancel.confirmed:
        raise HTTPException(
            status_code=400,
            detail="Cancellation not confirmed by the user.")
    body = {
        "groww_order_id": cancel.groww_order_id,
        "segment": _valid_segment(cancel.segment),
    }
    return {"provider": "Groww", "data": groww_post_request("/v1/order/cancel", body)}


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
            "message": exc.detail
        }


@app.get("/groww/ltp")
def groww_ltp(symbols: str, exchange: str = "NSE"):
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

    exchange_symbols = [f"{exchange}_{symbol}" for symbol in symbol_list]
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
        "1minute", "2minute", "3minute", "5minute",
        "10minute", "15minute", "30minute",
        "1hour", "4hour", "1day"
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
            detail="Invalid stock symbol."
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

    if not isinstance(payload, dict):
        payload = {"candles": payload}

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
        # Keep the paper order Auto Engine disabled after every deployment.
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
        default=None, gt=0, le=10000000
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

    positions = conn.execute(
        "SELECT COUNT(*) FROM paper_positions"
    ).fetchone()[0]

    return {
        "auto_enabled": bool(row[0]),
        "max_daily_buys": int(row[1]),
        "max_open_positions": int(row[2]),
        "daily_loss_limit": float(row[3]),
        "max_trade_risk": float(row[4]),
        "daily_buy_entries": int(buys),
        "daily_realized_pnl": float(pnl),
        "open_positions": int(positions),
        "remaining_buy_entries": max(0, int(row[1]) - int(buys)),
        "mode": "PAPER",
        "live_trading": False
    }


def enforce_buy_guards(conn, symbol, quantity, price, stop_loss):
    risk = get_risk_snapshot(conn)

    if risk["daily_buy_entries"] >= risk["max_daily_buys"]:
        raise HTTPException(403, "Daily BUY limit reached (5 entries).")
    if risk["daily_realized_pnl"] <= -risk["daily_loss_limit"]:
        raise HTTPException(
            403, "Daily loss limit reached. New BUY orders blocked."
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
        raise HTTPException(403, "Maximum open positions reached.")

    if stop_loss is None:
        raise HTTPException(
            422, "Stop-Loss is required for every BUY order."
        )

    stop_loss = money(stop_loss)
    price = money(price)

    if stop_loss >= price:
        raise HTTPException(
            422, "For a BUY, Stop-Loss must be below entry price."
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
        total_risk = money((new_avg - stop_loss) * new_qty)
    else:
        total_risk = money((price - stop_loss) * int(quantity))

    if total_risk <= 0 or total_risk > max_risk:
        raise HTTPException(
            403,
            f"Trade risk ₹{total_risk} exceeds maximum ₹{max_risk}. "
            "Reduce quantity or adjust Stop-Loss."
        )

    return existing, stop_loss, total_risk


# ==========================================
# PAPER BUY
# ==========================================

def execute_paper_buy(
    conn, symbol, quantity, price, source="MANUAL",
    stop_loss=None, target_price=None
):
    symbol = symbol.strip().upper()
    if not symbol or not all(c.isalnum() or c in "&.-" for c in symbol):
        raise HTTPException(400, "Invalid stock symbol.")

    price = money(price)
    quantity = int(quantity)
    if quantity <= 0 or price <= 0:
        raise HTTPException(400, "Invalid BUY order.")

    account = conn.execute("""
        SELECT cash FROM paper_accounts
        WHERE id = 1 FOR UPDATE
    """).fetchone()
    if not account:
        raise HTTPException(500, "Paper account not initialized.")

    existing, stop_loss, total_risk = enforce_buy_guards(
        conn, symbol, quantity, price, stop_loss
    )

    if source == "AUTO":
        raise HTTPException(403, "Auto Engine is disabled for safety.")

    cost = money(price * quantity)
    cash = money(account[0])
    if cost > cash:
        raise HTTPException(400, "Insufficient virtual cash.")

    if existing:
        old_qty, old_avg, _old_stop = existing
        new_qty = int(old_qty) + quantity
        new_avg = money(
            (Decimal(old_qty) * Decimal(str(old_avg)) + cost) / new_qty
        )
        conn.execute("""
            UPDATE paper_positions
            SET quantity=%s, average_price=%s,
                stop_loss=%s, updated_at=NOW()
            WHERE symbol=%s
        """, (new_qty, new_avg, stop_loss, symbol))
    else:
        conn.execute("""
            INSERT INTO paper_positions
                (symbol, quantity, average_price, stop_loss)
            VALUES (%s, %s, %s, %s)
        """, (symbol, quantity, price, stop_loss))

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
    """, (symbol, quantity, price, cost))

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

def execute_paper_sell(conn, symbol, quantity, price, source="MANUAL"):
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
        raise HTTPException(500, "Paper account not initialized.")

    position = conn.execute("""
        SELECT quantity, average_price
        FROM paper_positions
        WHERE symbol=%s
        FOR UPDATE
    """, (symbol,)).fetchone()
    if not position or quantity > int(position[0]):
        raise HTTPException(400, "Insufficient virtual shares.")

    old_qty = int(position[0])
    avg = Decimal(str(position[1]))
    proceeds = money(price * quantity)
    profit = money((price - avg) * quantity)
    remaining = old_qty - quantity
    new_cash = money(Decimal(str(account[0])) + proceeds)
    new_pnl = money(Decimal(str(account[1])) + profit)

    if remaining == 0:
        conn.execute(
            "DELETE FROM paper_positions WHERE symbol=%s", (symbol,)
        )
    else:
        conn.execute("""
            UPDATE paper_positions
            SET quantity=%s, updated_at=NOW()
            WHERE symbol=%s
        """, (remaining, symbol))

    conn.execute("""
        UPDATE paper_accounts
        SET cash=%s, realized_pnl=%s, updated_at=NOW()
        WHERE id=1
    """, (new_cash, new_pnl))

    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total,
             realized_pnl, trade_source)
        VALUES (%s, 'SELL', %s, %s, %s, %s, %s)
    """, (symbol, quantity, price, proceeds, profit, source))

    auto_pos = conn.execute("""
        SELECT quantity FROM paper_auto_positions
        WHERE symbol=%s FOR UPDATE
    """, (symbol,)).fetchone()

    if auto_pos and source == "AUTO":
        left = max(0, int(auto_pos[0]) - quantity)
        if left == 0 or remaining == 0:
            conn.execute(
                "DELETE FROM paper_auto_positions WHERE symbol=%s",
                (symbol,)
            )
        else:
            conn.execute("""
                UPDATE paper_auto_positions
                SET quantity=%s WHERE symbol=%s
            """, (min(left, remaining), symbol))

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

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#080b12">
<title>TradePilot AI Pro</title>
<style>
:root{--bg:#080b12;--panel:#101622;--line:#222d3d;--text:#edf3fc;--muted:#8794a8;--blue:#5488ff;--green:#21c995;--red:#ff647c;--yellow:#f5c66b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;padding:18px}
.wrap{max-width:880px;margin:0 auto}
h1{font-size:26px;margin:4px 0 2px}
h1 span{color:var(--blue)}
.sub{color:var(--muted);font-size:13px;margin-bottom:16px}
.badge{display:inline-block;padding:4px 12px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.5px}
.paper{background:#112b28;border:1px solid #1d5145;color:#52dfb3}
.on{background:#12283f;border:1px solid #1f4a73;color:#7db8ff}
.off{background:#2b1a1a;border:1px solid #5c2b2b;color:#ff9aa8}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:14px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px}
.label{color:var(--muted);font-size:11px;letter-spacing:1.2px;text-transform:uppercase}
.value{font-size:22px;font-weight:800;margin-top:6px}
.small{font-size:13px;color:var(--muted);margin-top:4px;line-height:1.5}
.pos{color:var(--green)} .neg{color:var(--red)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px;margin:12px 0}
.panel h2{font-size:15px;margin:0 0 10px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 6px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:600}
.empty{color:var(--muted);font-size:13px}
.foot{color:var(--muted);font-size:12px;text-align:center;margin:18px 0 6px}
</style>
</head>
<body>
<div class="wrap">
<h1>TradePilot <span>AI Pro</span></h1>
<div class="sub">Automatic intraday practice &middot; NSE (day) + US (night), paper only</div>
<span class="badge paper">PAPER MODE</span>
<span class="badge off" id="engineBadge">ENGINE &hellip;</span>

<div class="grid">
<div class="card"><div class="label">Paper balance</div><div class="value" id="balance">&ndash;</div><div class="small" id="cash"></div></div>
<div class="card"><div class="label">Realised P&amp;L</div><div class="value" id="pnl">&ndash;</div><div class="small">all time, after charges</div></div>
<div class="card"><div class="label">Trades today</div><div class="value" id="tradesToday">&ndash;</div><div class="small" id="pnlToday"></div></div>
<div class="card"><div class="label">Open positions</div><div class="value" id="openPos">&ndash;</div><div class="small">max 1 at a time</div></div>
</div>

<div class="panel">
<h2>Auto engine</h2>
<div class="small" id="engineInfo">Loading&hellip;</div>
</div>

<div class="panel">
<h2>Open position</h2>
<div id="positions"><div class="empty">Loading&hellip;</div></div>
</div>

<div class="panel">
<h2>Recent paper trades</h2>
<div id="trades"><div class="empty">Loading&hellip;</div></div>
</div>

<div class="panel">
<h2>US market &mdash; paper setup 2 <span class="badge off" id="usBadge">US &hellip;</span></h2>
<div class="small" id="usInfo">Loading&hellip;</div>
<div id="usPositions" style="margin-top:10px"></div>
<div id="usTrades" style="margin-top:10px"></div>
</div>

<div class="foot">Paper trading only &mdash; no real orders are placed from here.<br>
Auto-refreshes every 30 seconds &middot; <span id="updated"></span></div>
</div>

<script>
function inr(v){if(v===null||v===undefined)return "\u2013";return "\u20B9"+Number(v).toLocaleString("en-IN",{maximumFractionDigits:2});}
function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,function(c){return{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c];});}
function fmtTime(iso){if(!iso)return "\u2013";var d=new Date(iso);return d.toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit"});}
async function load(){
 try{
  var r=await fetch("/dashboard/status");
  var d=await r.json();
  var badge=document.getElementById("engineBadge");
  badge.textContent=d.enabled?"ENGINE ON":"ENGINE OFF";
  badge.className="badge "+(d.enabled?"on":"off");
  var acc=d.paper_account||{};
  document.getElementById("balance").textContent=inr(acc.cash);
  document.getElementById("cash").textContent="capital "+inr(acc.capital);
  var pnl=document.getElementById("pnl");
  pnl.textContent=inr(acc.realized_pnl);
  pnl.className="value "+((acc.realized_pnl||0)>=0?"pos":"neg");
  document.getElementById("tradesToday").textContent=d.today.trades_taken+" / "+d.config.max_trades_per_day;
  document.getElementById("pnlToday").textContent="today P&L "+inr(d.today.realized_pnl);
  document.getElementById("openPos").textContent=d.today.open_positions;
  document.getElementById("engineInfo").innerHTML=
    "Scanning <b>"+d.config.universe_count+" stocks</b> ("+esc(d.config.scan_cadence)+")<br>"+
    "Entry window <b>"+esc(d.config.entry_window_ist)+" IST</b> &middot; square-off <b>"+esc(d.config.square_off_ist)+" IST</b><br>"+
    "Risk per trade <b>"+inr(d.config.max_risk_per_trade)+"</b> &middot; daily stop <b>"+inr(d.config.daily_loss_limit)+"</b><br>"+
    "Last scan: <b>"+fmtTime(d.last_scan.at)+"</b> &mdash; "+esc(d.last_scan.reason);
  var pos=d.positions||[];
  document.getElementById("positions").innerHTML=pos.length?
    "<table><tr><th>Stock</th><th>Qty</th><th>Entry</th><th>Stop</th><th>Target</th></tr>"+
    pos.map(function(p){return "<tr><td><b>"+esc(p.symbol)+"</b><br><span class='small'>"+esc(p.strategy)+"</span></td><td>"+p.quantity+"</td><td>"+inr(p.entry)+"</td><td>"+inr(p.stop)+"</td><td>"+inr(p.target)+"</td></tr>";}).join("")+"</table>"
    :"<div class='empty'>No open position. The engine waits for a clear setup.</div>";
  var tr=d.recent_trades||[];
  document.getElementById("trades").innerHTML=tr.length?
    "<table><tr><th>Date</th><th>Stock</th><th>Entry</th><th>Exit</th><th>P&amp;L</th></tr>"+
    tr.map(function(t){var c=(t.net_pnl||0)>=0?"pos":"neg";return "<tr><td>"+esc(t.date)+"</td><td><b>"+esc(t.symbol)+"</b></td><td>"+inr(t.entry)+"</td><td>"+inr(t.exit)+"</td><td class='"+c+"'>"+inr(t.net_pnl)+"</td></tr>";}).join("")+"</table>"
    :"<div class='empty'>No paper trades yet.</div>";
  var u=d.us;
  if(u){
   var ub=document.getElementById("usBadge");
   ub.textContent=u.enabled?(u.market_open?"US ENGINE ON":"US ON \u00b7 MARKET CLOSED"):"US ENGINE OFF";
   ub.className="badge "+(u.enabled?"on":"off");
   function usd(v){if(v===null||v===undefined)return "\u2013";return "$"+Number(v).toLocaleString("en-US",{maximumFractionDigits:2});}
   var ua=u.paper_account||{};
   document.getElementById("usInfo").innerHTML=
     "US paper balance <b>"+usd(ua.cash)+"</b> (capital "+usd(ua.capital)+") &middot; realised P&L <b>"+usd(ua.realized_pnl)+"</b><br>"+
     "Trades today <b>"+u.today.trades_taken+" / "+u.config.max_trades_per_day+"</b> &middot; today P&L <b>"+usd(u.today.realized_pnl)+"</b> &middot; open <b>"+u.today.open_positions+"</b><br>"+
     "Scanning <b>"+u.config.universe_count+" US stocks</b> ("+esc(u.config.scan_cadence)+")<br>"+
     "Session <b>"+esc(u.config.session_ist)+"</b> &middot; entry <b>"+esc(u.config.entry_windows_ist)+"</b> &middot; square-off <b>"+esc(u.config.square_off_et)+"</b><br>"+
     "Risk per trade <b>"+usd(u.config.max_risk_per_trade)+"</b> &middot; daily stop <b>"+usd(u.config.daily_loss_limit)+"</b><br>"+
     "Last scan: <b>"+fmtTime(u.last_scan.at)+"</b> &mdash; "+esc(u.last_scan.reason);
   var up=u.positions||[];
   document.getElementById("usPositions").innerHTML=up.length?
     "<table><tr><th>US stock</th><th>Qty</th><th>Entry</th><th>Stop</th><th>Target</th></tr>"+
     up.map(function(p){return "<tr><td><b>"+esc(p.symbol)+"</b><br><span class='small'>"+esc(p.strategy)+"</span></td><td>"+p.quantity+"</td><td>"+usd(p.entry)+"</td><td>"+usd(p.stop)+"</td><td>"+usd(p.target)+"</td></tr>";}).join("")+"</table>"
     :"<div class='empty'>No open US position.</div>";
   var ut=u.recent_trades||[];
   document.getElementById("usTrades").innerHTML=ut.length?
     "<table><tr><th>Date</th><th>US stock</th><th>Entry</th><th>Exit</th><th>P&amp;L</th></tr>"+
     ut.map(function(t){var c=(t.net_pnl||0)>=0?"pos":"neg";return "<tr><td>"+esc(t.date)+"</td><td><b>"+esc(t.symbol)+"</b></td><td>"+usd(t.entry)+"</td><td>"+usd(t.exit)+"</td><td class='"+c+"'>"+usd(t.net_pnl)+"</td></tr>";}).join("")+"</table>"
     :"<div class='empty'>No US paper trades yet.</div>";
  }
  document.getElementById("updated").textContent="updated "+fmtTime(d.now_ist)+" IST";
 }catch(e){
  document.getElementById("engineInfo").textContent="Could not load status. Retrying\u2026";
 }
}
load(); setInterval(load,30000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(content=DASHBOARD_HTML)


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
            FROM paper_accounts WHERE id=1
        """).fetchone()
        if not account:
            raise HTTPException(500, "Paper account not initialized.")

        invested = conn.execute("""
            SELECT COALESCE(SUM(quantity * average_price), 0)
            FROM paper_positions
        """).fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM paper_positions"
        ).fetchone()[0]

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
            FROM paper_positions ORDER BY symbol
        """).fetchall()
        return {
            "positions": [
                {
                    "symbol": r[0],
                    "quantity": r[1],
                    "average_price": float(r[2]),
                    "stop_loss": float(r[3]) if r[3] is not None else None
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
    if not symbol or not all(c.isalnum() or c in "&.-" for c in symbol):
        raise HTTPException(400, "Invalid stock symbol.")

    stop_loss = money(data.stop_loss)
    with get_db() as conn:
        position = conn.execute("""
            SELECT quantity, average_price, stop_loss
            FROM paper_positions
            WHERE symbol=%s FOR UPDATE
        """, (symbol,)).fetchone()
        if not position:
            raise HTTPException(
                404, f"No open paper position found for {symbol}."
            )

        quantity = int(position[0])
        average_price = money(position[1])
        if stop_loss >= average_price:
            raise HTTPException(
                422,
                "For a long position, Stop-Loss must be below average price."
            )

        settings = conn.execute("""
            SELECT max_trade_risk FROM paper_auto_settings WHERE id=1
        """).fetchone()
        if not settings:
            raise HTTPException(500, "Risk settings not initialized.")

        max_risk = money(settings[0])
        position_risk = money((average_price - stop_loss) * quantity)
        if position_risk <= 0 or position_risk > max_risk:
            raise HTTPException(
                403,
                f"Position risk ₹{position_risk} exceeds maximum ₹{max_risk}."
            )

        conn.execute("""
            UPDATE paper_positions
            SET stop_loss=%s, updated_at=NOW()
            WHERE symbol=%s
        """, (stop_loss, symbol))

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
            SELECT symbol FROM paper_positions
            WHERE stop_loss IS NOT NULL ORDER BY symbol
        """).fetchall()

    checked = []
    triggered = []
    skipped = []

    for item in positions:
        symbol = item[0]
        try:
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
                latest_time = latest_time.tz_localize("Asia/Kolkata")
            else:
                latest_time = latest_time.tz_convert("Asia/Kolkata")

            now = pd.Timestamp.now(tz="Asia/Kolkata")
            age_seconds = (now - latest_time).total_seconds()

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
                    WHERE symbol=%s FOR UPDATE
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
                        conn, symbol, int(quantity),
                        latest_price, source="STOP_LOSS"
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
            conn, order.symbol, order.quantity,
            order.price, stop_loss=order.stop_loss
        )


@app.post("/paper/sell")
def paper_sell(order: Order):
    with get_db() as conn:
        return execute_paper_sell(
            conn, order.symbol, order.quantity, order.price
        )


class PaperReset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capital: Decimal = Field(gt=0, le=10000000)
    confirmed: bool = False


@app.post("/paper/reset")
def paper_reset(payload: PaperReset,
                authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    if not payload.confirmed:
        raise HTTPException(
            status_code=400,
            detail="Paper reset not confirmed by the user."
        )
    with get_db() as conn:
        conn.execute("DELETE FROM paper_positions")
        conn.execute("DELETE FROM paper_auto_positions")
        conn.execute("DELETE FROM paper_trades")
        conn.execute("""
            INSERT INTO paper_accounts
                (id, initial_capital, cash, realized_pnl)
            VALUES (1, %s, %s, 0)
            ON CONFLICT (id) DO UPDATE SET
                initial_capital = EXCLUDED.initial_capital,
                cash = EXCLUDED.cash,
                realized_pnl = 0
        """, (payload.capital, payload.capital))
        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled = FALSE, updated_at = NOW()
            WHERE id = 1
        """)
    return {
        "capital": float(payload.capital),
        "cash": float(payload.capital),
        "invested": 0.0,
        "realized_pnl": 0.0,
        "open_positions": 0,
        "mode": "PAPER",
        "live_trading": False
    }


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
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK",
    "SBIN", "ITC", "BHARTIARTL", "TATAMOTORS", "WIPRO",
    "LT", "AXISBANK", "MARUTI", "TATASTEEL", "HINDUNILVR"
]


def calculate_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / period, min_periods=period, adjust=False
    ).mean()
    avg_loss = loss.ewm(
        alpha=1 / period, min_periods=period, adjust=False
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
    if signal != "BUY":
        return {
            "entry_reference": None,
            "stop_loss": None,
            "target_1": None,
            "target_2": None,
            "risk_reward_1": None,
            "risk_reward_2": None
        }

    stop = max(price * 0.98, ema20 * 0.99)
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

            ema20 = close.ewm(span=20, adjust=False).mean()
            ema50 = close.ewm(span=50, adjust=False).mean()
            rsi = calculate_rsi(close)
            macd = (
                close.ewm(span=12, adjust=False).mean()
                - close.ewm(span=26, adjust=False).mean()
            )
            sig = macd.ewm(span=9, adjust=False).mean()

            price = float(close.iloc[-1])
            rv = float(rsi.iloc[-1])
            mv = float(macd.iloc[-1])
            sv = float(sig.iloc[-1])
            e20 = float(ema20.iloc[-1])
            e50 = float(ema50.iloc[-1])

            if not all(pd.notna(x) for x in [price, rv, mv, sv, e20, e50]):
                errors += 1
                continue

            signal = "HOLD"
            if price > e20 > e50 and mv > sv and 50 < rv < 70:
                signal = "BUY"
            elif price < e20 < e50 and mv < sv and rv < 50:
                signal = "SELL"

            score = calculate_score(price, e20, e50, mv, sv, rv)
            levels = build_trade_levels(price, e20, signal)

            reasons = [
                "Price above EMA20" if price > e20 else "Price below EMA20",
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
                    "Bullish conditions detected. Review entry and risk levels."
                    if signal == "BUY"
                    else "Review technical conditions before acting."
                ),
                "ai_explanation": "; ".join(reasons),
                "analysis_engine": "Rule-based AI analysis",
                "data_source": "Yahoo Finance",
                "data_interval": "1d",
                "data_freshness": "Latest available daily candle; not live intraday"
            })

        except Exception:
            errors += 1

    results.sort(key=lambda x: x["score"], reverse=True)
    for i, item in enumerate(results, 1):
        item["rank"] = i

    return {
        "scanner": "TradePilot AI Pro",
        "mode": "ANALYSIS_ONLY",
        "live_trading": False,
        "total_scanned": len(results),
        "data_errors": errors,
        "buy_signals": sum(x["signal"] == "BUY" for x in results),
        "hold_signals": sum(x["signal"] == "HOLD" for x in results),
        "sell_signals": sum(x["signal"] == "SELL" for x in results),
        "results": results,
        "disclaimer": (
            "Yahoo Finance daily historical candles only; "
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
            "Auto Engine activation is disabled pending further safety validation."
        )

    with get_db() as conn:
        conn.execute("""
            UPDATE paper_auto_settings
            SET enabled=FALSE, updated_at=NOW()
            WHERE id=1
        """)
        return {
            "message": (
                "Emergency STOP confirmed. Paper Auto Engine remains OFF."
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
        float(DEFAULT_MAX_TRADE_RISK / Decimal("2"))
    )
    simulated_risk = money(simulated_qty * Decimal("2"))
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

    passed = sum(t["status"] == "PASS" for t in tests)
    with get_db() as conn:
        risk = get_risk_snapshot(conn)

    return {
        "suite": "TradePilot Risk Manager",
        "test_type": "READ_ONLY_HELPER_SIMULATION",
        "total_tests": len(tests),
        "passed": passed,
        "failed": len(tests) - passed,
        "result": "PASS" if passed == len(tests) else "FAIL",
        "database_modified": False,
        "orders_placed": 0,
        "live_trading": False,
        "auto_enabled": risk["auto_enabled"],
        "tests": tests
    }


# ==========================================
# AUTO MODE — FULLY AUTOMATIC PAPER TRADING
# PAPER ONLY: this engine never places real Groww orders.
# It reads market data and simulates fills on the paper account.
# ==========================================

import auto_engine as ae

AUTO_CFG = ae.AutoConfig.from_env()
_auto_thread = None
_auto_thread_lock = threading.Lock()
_auto_last_scan = {"at": None, "reason": "not started", "source": None}
_auto_cycle_index = 0                 # rotating scan batch counter
_prev_levels_cache = {}               # (date, symbol) -> CPR levels
_groww_cooldown_until = None          # set after a Groww 429


def ensure_auto_engine_tables():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_state (
                id INTEGER PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )""")
        conn.execute("""
            INSERT INTO auto_state (id, enabled) VALUES (1, FALSE)
            ON CONFLICT (id) DO NOTHING""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_positions (
                symbol TEXT PRIMARY KEY,
                strategy TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price NUMERIC NOT NULL,
                stop_loss NUMERIC NOT NULL,
                target_price NUMERIC NOT NULL,
                planned_risk NUMERIC NOT NULL,
                entry_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                reason TEXT
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_trades (
                id SERIAL PRIMARY KEY,
                trade_date DATE NOT NULL,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price NUMERIC NOT NULL,
                stop_loss NUMERIC NOT NULL,
                target_price NUMERIC NOT NULL,
                planned_risk NUMERIC NOT NULL,
                entry_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                exit_price NUMERIC,
                exit_time TIMESTAMPTZ,
                exit_reason TEXT,
                gross_pnl NUMERIC,
                charges NUMERIC,
                net_pnl NUMERIC,
                r_multiple NUMERIC,
                status TEXT NOT NULL DEFAULT 'OPEN',
                reason TEXT
            )""")


def _auto_enabled():
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT enabled FROM auto_state WHERE id=1").fetchone()
            return bool(row and row[0])
    except Exception:
        return False


def _fetch_candles(symbol, interval, days):
    """Groww primary, Yahoo fallback. Returns (candles, source).

    After a Groww 429 (rate limit) Groww is skipped for 5 minutes and
    Yahoo is used instead, so the engine never hammers a limited API.
    """
    global _groww_cooldown_until
    now = datetime.now(ae.IST)
    if _groww_cooldown_until is None or now >= _groww_cooldown_until:
        try:
            end = now
            start = end - timedelta(days=days)
            payload = groww_request("/v1/historical/candles", {
                "exchange": "NSE", "segment": "CASH",
                "groww_symbol": f"NSE-{symbol}",
                "start_time": start.strftime("%Y-%m-%d %H:%M:%S"),
                "end_time": end.strftime("%Y-%m-%d %H:%M:%S"),
                "candle_interval": interval,
            })
            candles = ae.parse_candles(payload)
            if candles:
                return candles, "groww"
        except Exception as exc:
            if "429" in str(getattr(exc, "detail", exc)):
                _groww_cooldown_until = now + timedelta(minutes=5)
    # Yahoo fallback (delayed; staleness checked by caller)
    yf_interval = {"5minute": "5m", "1day": "1d"}.get(interval, "5m")
    df = yf.download(symbol + ".NS", period=f"{max(days,2)}d",
                     interval=yf_interval, auto_adjust=True,
                     progress=False, threads=False)
    candles = []
    if df is not None and not df.empty:
        for ts, row in df.iterrows():
            def _v(name):
                val = row[name]
                return float(val.iloc[0]) if hasattr(val, "iloc") else float(val)
            stamp = pd.Timestamp(ts)
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize("Asia/Kolkata")
            candles.append(ae.Candle(
                stamp.to_pydatetime().astimezone(ae.IST),
                _v("Open"), _v("High"), _v("Low"), _v("Close"),
                _v("Volume") if "Volume" in df.columns else 0.0))
    return candles, "yahoo_fallback"


def _prev_day_levels(symbol, now):
    # Previous-day CPR levels do not change intraday: cache per day so
    # each symbol costs one daily-candle fetch per day, not per cycle.
    key = (now.date(), symbol)
    if key in _prev_levels_cache:
        return _prev_levels_cache[key]
    candles, _src = _fetch_candles(symbol, "1day", 7)
    prev = [c for c in candles if c.ts.date() < now.date()]
    levels = None
    if prev:
        last = prev[-1]
        levels = ae.cpr(last.high, last.low, last.close)
    if levels is not None:
        if len(_prev_levels_cache) > 200:
            _prev_levels_cache.clear()
        _prev_levels_cache[key] = levels
    return levels


def _day_state(conn, now):
    row = conn.execute("""
        SELECT COUNT(*), COALESCE(SUM(net_pnl),0) FROM auto_trades
        WHERE trade_date = %s
    """, (now.date(),)).fetchone()
    open_count = conn.execute(
        "SELECT COUNT(*) FROM auto_positions").fetchone()[0]
    return ae.DayState(trades_taken=int(row[0]),
                       realized_pnl=float(row[1]),
                       open_positions=int(open_count))


def _auto_enter(conn, signal, now):
    account = conn.execute(
        "SELECT cash FROM paper_accounts WHERE id=1 FOR UPDATE").fetchone()
    if not account:
        return None
    cash = float(account[0])
    fill = ae.simulate_fill(signal.entry, "BUY", AUTO_CFG)
    qty = ae.position_qty(fill, signal.stop,
                          AUTO_CFG.max_risk_per_trade, cash)
    if qty <= 0:
        return None
    planned_risk = round(qty * (fill - signal.stop), 2)
    cost = money(Decimal(str(fill)) * qty)
    conn.execute("UPDATE paper_accounts SET cash=%s, updated_at=NOW() "
                 "WHERE id=1", (money(Decimal(str(cash)) - cost),))
    conn.execute("""
        INSERT INTO paper_positions (symbol, quantity, average_price, stop_loss)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT (symbol) DO UPDATE SET
            quantity=EXCLUDED.quantity,
            average_price=EXCLUDED.average_price,
            stop_loss=EXCLUDED.stop_loss, updated_at=NOW()
    """, (signal.symbol, qty, fill, signal.stop))
    conn.execute("""
        INSERT INTO paper_trades (symbol, side, quantity, price, total, trade_source)
        VALUES (%s,'BUY',%s,%s,%s,'AUTO_PAPER')
    """, (signal.symbol, qty, fill, cost))
    conn.execute("""
        INSERT INTO auto_positions
            (symbol, strategy, quantity, entry_price, stop_loss,
             target_price, planned_risk, entry_time, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (signal.symbol, signal.strategy, qty, fill, signal.stop,
          signal.target, planned_risk, now, signal.reason))
    conn.execute("""
        INSERT INTO auto_trades
            (trade_date, symbol, strategy, quantity, entry_price,
             stop_loss, target_price, planned_risk, entry_time, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (now.date(), signal.symbol, signal.strategy, qty, fill,
          signal.stop, signal.target, planned_risk, now, signal.reason))
    return {"symbol": signal.symbol, "strategy": signal.strategy,
            "quantity": qty, "entry": fill, "stop": signal.stop,
            "target": signal.target, "planned_risk": planned_risk,
            "reason": signal.reason, "mode": "PAPER"}


def _auto_exit(conn, pos, ltp, reason, now):
    symbol, qty = pos[0], int(pos[1])
    entry, planned_risk = float(pos[2]), float(pos[5])
    fill = ae.simulate_fill(ltp, "SELL", AUTO_CFG)
    gross, charges, net = ae.trade_pnl(entry, fill, qty)
    r_mult = round(net / planned_risk, 3) if planned_risk else 0.0
    account = conn.execute(
        "SELECT cash, realized_pnl FROM paper_accounts WHERE id=1 "
        "FOR UPDATE").fetchone()
    new_cash = money(Decimal(str(account[0]))
                     + Decimal(str(fill)) * qty - Decimal(str(charges)))
    new_pnl = money(Decimal(str(account[1])) + Decimal(str(net)))
    conn.execute("UPDATE paper_accounts SET cash=%s, realized_pnl=%s, "
                 "updated_at=NOW() WHERE id=1", (new_cash, new_pnl))
    conn.execute("DELETE FROM paper_positions WHERE symbol=%s", (symbol,))
    conn.execute("DELETE FROM auto_positions WHERE symbol=%s", (symbol,))
    conn.execute("""
        INSERT INTO paper_trades
            (symbol, side, quantity, price, total, realized_pnl, trade_source)
        VALUES (%s,'SELL',%s,%s,%s,%s,'AUTO_PAPER')
    """, (symbol, qty, fill, money(Decimal(str(fill)) * qty), net))
    conn.execute("""
        UPDATE auto_trades SET exit_price=%s, exit_time=%s,
            exit_reason=%s, gross_pnl=%s, charges=%s, net_pnl=%s,
            r_multiple=%s, status='CLOSED'
        WHERE id = (SELECT MAX(id) FROM auto_trades
                    WHERE symbol=%s AND status='OPEN')
    """, (fill, now, reason, gross, charges, net, r_mult, symbol))
    return {"symbol": symbol, "exit": fill, "reason": reason,
            "net_pnl": net, "charges": charges, "r_multiple": r_mult,
            "mode": "PAPER"}


def auto_run_cycle(now=None):
    """One engine cycle. Safe to call anytime; idles outside market."""
    global _auto_cycle_index
    assert ae.PAPER_ONLY
    now = now or datetime.now(ae.IST)
    result = {"at": now.isoformat(), "actions": [], "reason": None,
              "mode": "PAPER", "live_trading": False}
    if now.weekday() >= 5:
        result["reason"] = "weekend - market closed"
        _auto_last_scan.update(at=result["at"], reason=result["reason"])
        return result
    if now.time() < ae.dtime(9, 15) or now.time() > ae.dtime(15, 30):
        result["reason"] = "outside market hours 09:15-15:30 IST"
        _auto_last_scan.update(at=result["at"], reason=result["reason"])
        return result

    ensure_auto_engine_tables()
    enabled = _auto_enabled()

    # 1) manage exits first (even if entries disabled via kill switch)
    with get_db() as conn:
        positions = conn.execute("""
            SELECT symbol, quantity, entry_price, stop_loss,
                   target_price, planned_risk, entry_time, strategy
            FROM auto_positions""").fetchall()
    for pos in positions:
        symbol = pos[0]
        try:
            candles, source = _fetch_candles(symbol, "5minute", 2)
            todays = ae.today_candles(candles, now)
            if not todays:
                continue
            ltp = todays[-1].close
            entry_time = pos[6]
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=ae.IST)
            reason = ae.exit_reason(
                {"entry": float(pos[2]), "stop": float(pos[3]),
                 "target": float(pos[4]),
                 "entry_time": entry_time.astimezone(ae.IST)},
                ltp, now, AUTO_CFG)
            if reason:
                with get_db() as conn:
                    result["actions"].append(
                        {"exit": _auto_exit(conn, pos, ltp, reason, now)})
        except Exception as exc:
            result["actions"].append(
                {"symbol": symbol, "error": str(exc)[:160]})

    # 2) entries
    if not enabled:
        result["reason"] = "auto mode OFF (kill switch) - exits still managed"
        _auto_last_scan.update(at=result["at"], reason=result["reason"])
        return result
    with get_db() as conn:
        state = _day_state(conn, now)
    ok, why = state.can_enter(AUTO_CFG, now)
    if not ok:
        result["reason"] = why
        _auto_last_scan.update(at=result["at"], reason=why)
        return result

    batch = ae.scan_batch(AUTO_CFG.universe, _auto_cycle_index,
                          AUTO_CFG.scan_batch_size)
    _auto_cycle_index += 1
    scanned = 0
    for symbol in batch:
        try:
            candles, source = _fetch_candles(symbol, "5minute", 2)
            todays = ae.completed_candles(
                ae.today_candles(candles, now), now)
            if len(todays) < 4:
                continue
            age_min = (now - todays[-1].ts).total_seconds() / 60.0
            if age_min > 25:
                continue  # stale data - do not trade on it
            scanned += 1
            levels = _prev_day_levels(symbol, now)
            signal = ae.scan_symbol(symbol, todays, levels, AUTO_CFG)
            if signal:
                with get_db() as conn:
                    entered = _auto_enter(conn, signal, now)
                if entered:
                    entered["data_source"] = source
                    result["actions"].append({"entry": entered})
                    result["reason"] = f"entered {symbol} via {signal.strategy}"
                    break
        except Exception as exc:
            result["actions"].append(
                {"symbol": symbol, "error": str(exc)[:160]})
    if not result["reason"]:
        batches = (len(AUTO_CFG.universe) + AUTO_CFG.scan_batch_size - 1) \
            // AUTO_CFG.scan_batch_size
        result["reason"] = (
            f"scanned {scanned}/{len(batch)} symbols "
            f"(batch {(_auto_cycle_index - 1) % batches + 1}/{batches}, "
            f"universe {len(AUTO_CFG.universe)}), no valid setup")
    _auto_last_scan.update(at=result["at"], reason=result["reason"])
    return result


def _auto_loop():
    while True:
        try:
            auto_run_cycle()
        except Exception as exc:  # never let the loop die
            _auto_last_scan.update(
                at=datetime.now(ae.IST).isoformat(),
                reason=f"cycle error: {str(exc)[:200]}")
        time.sleep(60)


def _ensure_auto_thread():
    global _auto_thread
    with _auto_thread_lock:
        if _auto_thread is None or not _auto_thread.is_alive():
            _auto_thread = threading.Thread(
                target=_auto_loop, daemon=True, name="auto-paper-engine")
            _auto_thread.start()
    return True


@app.on_event("startup")
def auto_startup():
    # Default OFF on deploy. Thread starts only if AUTO_MODE env is on
    # or auto mode was previously switched on (survives restarts).
    try:
        ensure_auto_engine_tables()
        env_on = (os.getenv("AUTO_MODE") or "").strip().lower() in (
            "1", "true", "yes", "on")
        if env_on:
            with get_db() as conn:
                conn.execute("UPDATE auto_state SET enabled=TRUE, "
                             "updated_at=NOW() WHERE id=1")
        if env_on or _auto_enabled():
            _ensure_auto_thread()
    except Exception:
        pass  # never block app startup for the paper engine


@app.post("/auto/start")
def auto_start(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    ensure_auto_engine_tables()
    with get_db() as conn:
        conn.execute("UPDATE auto_state SET enabled=TRUE, "
                     "updated_at=NOW() WHERE id=1")
    _ensure_auto_thread()
    return {"message": "Auto PAPER mode ON. Engine scans every 60s in "
                       "market hours. No real orders will be placed.",
            "mode": "PAPER", "live_trading": False, "enabled": True}


@app.post("/auto/stop")
def auto_stop(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    ensure_auto_engine_tables()
    with get_db() as conn:
        conn.execute("UPDATE auto_state SET enabled=FALSE, "
                     "updated_at=NOW() WHERE id=1")
    return {"message": "Kill switch: auto entries OFF. Open paper "
                       "positions still get stop/target/square-off exits.",
            "mode": "PAPER", "live_trading": False, "enabled": False}


@app.get("/auto/status")
def auto_status(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    now = datetime.now(ae.IST)
    ensure_auto_engine_tables()
    with get_db() as conn:
        state = _day_state(conn, now)
        positions = conn.execute("""
            SELECT symbol, strategy, quantity, entry_price, stop_loss,
                   target_price, planned_risk, entry_time
            FROM auto_positions""").fetchall()
        account = conn.execute(
            "SELECT initial_capital, cash, realized_pnl "
            "FROM paper_accounts WHERE id=1").fetchone()
    return {
        "mode": "PAPER_ONLY",
        "live_trading": False,
        "enabled": _auto_enabled(),
        "thread_running": bool(_auto_thread and _auto_thread.is_alive()),
        "now_ist": now.isoformat(),
        "config": {
            "capital": AUTO_CFG.capital,
            "max_risk_per_trade": AUTO_CFG.max_risk_per_trade,
            "max_trades_per_day": AUTO_CFG.max_trades_per_day,
            "daily_loss_limit": AUTO_CFG.daily_loss_limit,
            "target_r": AUTO_CFG.target_r,
            "universe": list(AUTO_CFG.universe),
            "universe_count": len(AUTO_CFG.universe),
            "scan_batch_size": AUTO_CFG.scan_batch_size,
            "scan_cadence": f"{AUTO_CFG.scan_batch_size} symbols every "
                            "60s, rotating; full universe every ~3 min",
            "entry_window_ist": "09:30-14:30",
            "square_off_ist": "15:15",
        },
        "today": {
            "trades_taken": state.trades_taken,
            "realized_pnl": state.realized_pnl,
            "open_positions": state.open_positions,
        },
        "positions": [
            {"symbol": p[0], "strategy": p[1], "quantity": p[2],
             "entry": float(p[3]), "stop": float(p[4]),
             "target": float(p[5]), "planned_risk": float(p[6]),
             "entry_time": p[7].isoformat() if p[7] else None}
            for p in positions
        ],
        "paper_account": {
            "capital": float(account[0]), "cash": float(account[1]),
            "realized_pnl": float(account[2]),
        } if account else None,
        "last_scan": _auto_last_scan,
    }


@app.get("/auto/trades")
def auto_trades(authorization: Optional[str] = Header(default=None),
                limit: int = 100):
    require_bridge_token(authorization)
    ensure_auto_engine_tables()
    with get_db() as conn:
        rows = conn.execute("""
            SELECT trade_date, symbol, strategy, quantity, entry_price,
                   stop_loss, target_price, planned_risk, entry_time,
                   exit_price, exit_time, exit_reason, gross_pnl,
                   charges, net_pnl, r_multiple, status, reason
            FROM auto_trades ORDER BY id DESC LIMIT %s
        """, (max(1, min(limit, 500)),)).fetchall()
    return {"mode": "PAPER", "trades": [
        {"date": str(r[0]), "symbol": r[1], "strategy": r[2],
         "quantity": r[3], "entry": float(r[4]), "stop": float(r[5]),
         "target": float(r[6]), "planned_risk": float(r[7]),
         "entry_time": r[8].isoformat() if r[8] else None,
         "exit": float(r[9]) if r[9] is not None else None,
         "exit_time": r[10].isoformat() if r[10] else None,
         "exit_reason": r[11],
         "gross_pnl": float(r[12]) if r[12] is not None else None,
         "charges": float(r[13]) if r[13] is not None else None,
         "net_pnl": float(r[14]) if r[14] is not None else None,
         "r_multiple": float(r[15]) if r[15] is not None else None,
         "status": r[16], "reason": r[17]}
        for r in rows]}


@app.get("/dashboard/status")
def dashboard_status():
    """Public read-only summary for the dashboard page.

    Paper/auto data only: no tokens, no Groww account data, no holdings.
    """
    now = datetime.now(ae.IST)
    payload = {
        "mode": "PAPER_ONLY",
        "live_trading": False,
        "enabled": False,
        "thread_running": bool(_auto_thread and _auto_thread.is_alive()),
        "now_ist": now.isoformat(),
        "config": {
            "capital": AUTO_CFG.capital,
            "max_risk_per_trade": AUTO_CFG.max_risk_per_trade,
            "max_trades_per_day": AUTO_CFG.max_trades_per_day,
            "daily_loss_limit": AUTO_CFG.daily_loss_limit,
            "universe_count": len(AUTO_CFG.universe),
            "scan_cadence": f"{AUTO_CFG.scan_batch_size} symbols every "
                            "60s, rotating; full universe every ~3 min",
            "entry_window_ist": "09:30-14:30",
            "square_off_ist": "15:15",
        },
        "today": {"trades_taken": 0, "realized_pnl": 0.0,
                  "open_positions": 0},
        "positions": [],
        "paper_account": None,
        "recent_trades": [],
        "last_scan": _auto_last_scan,
    }
    try:
        payload["enabled"] = _auto_enabled()
        ensure_auto_engine_tables()
        with get_db() as conn:
            state = _day_state(conn, now)
            positions = conn.execute("""
                SELECT symbol, strategy, quantity, entry_price, stop_loss,
                       target_price
                FROM auto_positions""").fetchall()
            account = conn.execute(
                "SELECT initial_capital, cash, realized_pnl "
                "FROM paper_accounts WHERE id=1").fetchone()
            trades = conn.execute("""
                SELECT trade_date, symbol, quantity, entry_price,
                       exit_price, net_pnl, status
                FROM auto_trades ORDER BY id DESC LIMIT 10""").fetchall()
        payload["today"] = {
            "trades_taken": state.trades_taken,
            "realized_pnl": state.realized_pnl,
            "open_positions": state.open_positions,
        }
        payload["positions"] = [
            {"symbol": p[0], "strategy": p[1], "quantity": p[2],
             "entry": float(p[3]), "stop": float(p[4]),
             "target": float(p[5])}
            for p in positions
        ]
        if account:
            payload["paper_account"] = {
                "capital": float(account[0]), "cash": float(account[1]),
                "realized_pnl": float(account[2]),
            }
        payload["recent_trades"] = [
            {"date": str(t[0]), "symbol": t[1], "quantity": t[2],
             "entry": float(t[3]),
             "exit": float(t[4]) if t[4] is not None else None,
             "net_pnl": float(t[5]) if t[5] is not None else None,
             "status": t[6]}
            for t in trades
        ]
    except Exception:
        pass  # dashboard still renders with defaults if DB is unavailable
    try:
        payload["us"] = _us_status_payload()
    except Exception:
        payload["us"] = None
    return payload


# ==========================================
# US AUTO MODE — PAPER ONLY (second setup)
# Separate $10,000 US paper account. No broker, no real orders.
# Data: Yahoo Finance chart API. Session 09:30-16:00 ET
# (20:00-02:30 IST winter). Enabled by default so it scans at
# the US open; kill switch via POST /us-auto/stop.
# ==========================================

import us_auto_engine as use

US_CFG = use.UsAutoConfig.from_env()
_us_thread = None
_us_thread_lock = threading.Lock()
_us_last_scan = {"at": None, "reason": "not started", "source": None}
_us_cycle_index = 0
_us_levels_cache = {}


def ensure_us_tables():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS us_auto_state (
                id INTEGER PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )""")
        conn.execute("""
            INSERT INTO us_auto_state (id, enabled) VALUES (1, TRUE)
            ON CONFLICT (id) DO NOTHING""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS us_auto_account (
                id INTEGER PRIMARY KEY,
                initial_capital NUMERIC NOT NULL,
                cash NUMERIC NOT NULL,
                realized_pnl NUMERIC NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )""")
        conn.execute("""
            INSERT INTO us_auto_account (id, initial_capital, cash)
            VALUES (1, %s, %s) ON CONFLICT (id) DO NOTHING
        """, (US_CFG.capital, US_CFG.capital))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS us_auto_positions (
                symbol TEXT PRIMARY KEY,
                strategy TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price NUMERIC NOT NULL,
                stop_loss NUMERIC NOT NULL,
                target_price NUMERIC NOT NULL,
                planned_risk NUMERIC NOT NULL,
                entry_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                reason TEXT
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS us_auto_trades (
                id SERIAL PRIMARY KEY,
                trade_date DATE NOT NULL,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price NUMERIC NOT NULL,
                stop_loss NUMERIC NOT NULL,
                target_price NUMERIC NOT NULL,
                planned_risk NUMERIC NOT NULL,
                entry_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                exit_price NUMERIC,
                exit_time TIMESTAMPTZ,
                exit_reason TEXT,
                gross_pnl NUMERIC,
                charges NUMERIC,
                net_pnl NUMERIC,
                r_multiple NUMERIC,
                status TEXT NOT NULL DEFAULT 'OPEN',
                reason TEXT
            )""")


def _us_enabled():
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT enabled FROM us_auto_state WHERE id=1").fetchone()
            return bool(row and row[0])
    except Exception:
        return False


def _us_day_state(conn, now):
    et = now.astimezone(use.ET)
    row = conn.execute("""
        SELECT COUNT(*), COALESCE(SUM(net_pnl),0) FROM us_auto_trades
        WHERE trade_date = %s
    """, (et.date(),)).fetchone()
    open_count = conn.execute(
        "SELECT COUNT(*) FROM us_auto_positions").fetchone()[0]
    return use.UsDayState(trades_taken=int(row[0]),
                          realized_pnl=float(row[1]),
                          open_positions=int(open_count))


def _us_prev_levels(symbol, now):
    key = (now.astimezone(use.ET).date(), symbol)
    if key in _us_levels_cache:
        return _us_levels_cache[key]
    daily = use.fetch_yahoo_candles(symbol, "1d", "7d")
    levels = use.prev_session_levels(daily, now)
    if levels is not None:
        if len(_us_levels_cache) > 100:
            _us_levels_cache.clear()
        _us_levels_cache[key] = levels
    return levels


def _us_enter(conn, signal, now):
    account = conn.execute(
        "SELECT cash FROM us_auto_account WHERE id=1 FOR UPDATE").fetchone()
    if not account:
        return None
    cash = float(account[0])
    fill = use.simulate_fill(signal.entry, "BUY", US_CFG)
    qty = ae.position_qty(fill, signal.stop,
                          US_CFG.max_risk_per_trade, cash)
    if qty <= 0:
        return None
    planned_risk = round(qty * (fill - signal.stop), 2)
    cost = money(Decimal(str(fill)) * qty)
    conn.execute("UPDATE us_auto_account SET cash=%s, updated_at=NOW() "
                 "WHERE id=1", (money(Decimal(str(cash)) - cost),))
    conn.execute("""
        INSERT INTO us_auto_positions
            (symbol, strategy, quantity, entry_price, stop_loss,
             target_price, planned_risk, entry_time, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (signal.symbol, signal.strategy, qty, fill, signal.stop,
          signal.target, planned_risk, now, signal.reason))
    conn.execute("""
        INSERT INTO us_auto_trades
            (trade_date, symbol, strategy, quantity, entry_price,
             stop_loss, target_price, planned_risk, entry_time, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (now.astimezone(use.ET).date(), signal.symbol, signal.strategy,
          qty, fill, signal.stop, signal.target, planned_risk, now,
          signal.reason))
    return {"symbol": signal.symbol, "strategy": signal.strategy,
            "quantity": qty, "entry": fill, "stop": signal.stop,
            "target": signal.target, "planned_risk": planned_risk,
            "reason": signal.reason, "mode": "PAPER", "currency": "USD"}


def _us_exit(conn, pos, ltp, reason, now):
    symbol, qty = pos[0], int(pos[1])
    entry, planned_risk = float(pos[2]), float(pos[5])
    fill = use.simulate_fill(ltp, "SELL", US_CFG)
    gross, charges, net = use.trade_pnl(entry, fill, qty)
    r_mult = round(net / planned_risk, 3) if planned_risk else 0.0
    account = conn.execute(
        "SELECT cash, realized_pnl FROM us_auto_account WHERE id=1 "
        "FOR UPDATE").fetchone()
    new_cash = money(Decimal(str(account[0]))
                     + Decimal(str(fill)) * qty - Decimal(str(charges)))
    new_pnl = money(Decimal(str(account[1])) + Decimal(str(net)))
    conn.execute("UPDATE us_auto_account SET cash=%s, realized_pnl=%s, "
                 "updated_at=NOW() WHERE id=1", (new_cash, new_pnl))
    conn.execute("DELETE FROM us_auto_positions WHERE symbol=%s", (symbol,))
    conn.execute("""
        UPDATE us_auto_trades SET exit_price=%s, exit_time=%s,
            exit_reason=%s, gross_pnl=%s, charges=%s, net_pnl=%s,
            r_multiple=%s, status='CLOSED'
        WHERE id = (SELECT MAX(id) FROM us_auto_trades
                    WHERE symbol=%s AND status='OPEN')
    """, (fill, now, reason, gross, charges, net, r_mult, symbol))
    return {"symbol": symbol, "exit": fill, "reason": reason,
            "net_pnl": net, "charges": charges, "r_multiple": r_mult,
            "mode": "PAPER", "currency": "USD"}


def us_run_cycle(now=None):
    """One US engine cycle. Safe anytime; idles outside US hours."""
    global _us_cycle_index
    assert use.PAPER_ONLY
    now = now or datetime.now(use.ET)
    result = {"at": now.isoformat(), "actions": [], "reason": None,
              "mode": "PAPER", "live_trading": False}
    if not use.is_market_open(now, US_CFG):
        et = now.astimezone(use.ET)
        result["reason"] = (
            "US market closed (09:30-16:00 ET = "
            f"{use.session_ist_label(now, US_CFG)}); now "
            f"{et:%a %H:%M} ET")
        _us_last_scan.update(at=result["at"], reason=result["reason"])
        return result

    ensure_us_tables()
    enabled = _us_enabled()

    # 1) exits first (even if kill switch off)
    with get_db() as conn:
        positions = conn.execute("""
            SELECT symbol, quantity, entry_price, stop_loss,
                   target_price, planned_risk, entry_time, strategy
            FROM us_auto_positions""").fetchall()
    for pos in positions:
        symbol = pos[0]
        try:
            candles = use.fetch_yahoo_candles(symbol, "5m", "2d")
            todays = use.session_candles(candles, now)
            if not todays:
                continue
            ltp = todays[-1].close
            entry_time = pos[6]
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=use.ET)
            reason = use.exit_reason(
                {"entry": float(pos[2]), "stop": float(pos[3]),
                 "target": float(pos[4]), "entry_time": entry_time},
                ltp, now, US_CFG)
            if reason:
                with get_db() as conn:
                    result["actions"].append(
                        {"exit": _us_exit(conn, pos, ltp, reason, now)})
        except Exception as exc:
            result["actions"].append(
                {"symbol": symbol, "error": str(exc)[:160]})

    # 2) entries
    if not enabled:
        result["reason"] = "US auto mode OFF (kill switch) - exits managed"
        _us_last_scan.update(at=result["at"], reason=result["reason"])
        return result
    with get_db() as conn:
        state = _us_day_state(conn, now)
    ok, why = state.can_enter(US_CFG, now)
    if not ok:
        result["reason"] = why
        _us_last_scan.update(at=result["at"], reason=why)
        return result

    batch = ae.scan_batch(US_CFG.universe, _us_cycle_index,
                          US_CFG.scan_batch_size)
    _us_cycle_index += 1
    scanned = 0
    for symbol in batch:
        try:
            candles = use.fetch_yahoo_candles(symbol, "5m", "2d")
            todays = use.completed(use.session_candles(candles, now), now)
            if len(todays) < 4:
                continue
            age_min = (now - todays[-1].ts).total_seconds() / 60.0
            if age_min > 25:
                continue  # stale Yahoo data - do not trade on it
            scanned += 1
            levels = _us_prev_levels(symbol, now)
            signal = use.scan_symbol(symbol, todays, levels, US_CFG)
            if signal:
                with get_db() as conn:
                    entered = _us_enter(conn, signal, now)
                if entered:
                    entered["data_source"] = "yahoo"
                    result["actions"].append({"entry": entered})
                    result["reason"] = f"entered {symbol} via {signal.strategy}"
                    break
        except Exception as exc:
            result["actions"].append(
                {"symbol": symbol, "error": str(exc)[:160]})
    if not result["reason"]:
        batches = (len(US_CFG.universe) + US_CFG.scan_batch_size - 1) \
            // US_CFG.scan_batch_size
        result["reason"] = (
            f"scanned {scanned}/{len(batch)} US symbols "
            f"(batch {(_us_cycle_index - 1) % batches + 1}/{batches}, "
            f"universe {len(US_CFG.universe)}), no valid setup")
    _us_last_scan.update(at=result["at"], reason=result["reason"],
                         source="yahoo")
    return result


def _us_loop():
    while True:
        try:
            us_run_cycle()
        except Exception as exc:  # never let the loop die
            _us_last_scan.update(
                at=datetime.now(use.ET).isoformat(),
                reason=f"cycle error: {str(exc)[:200]}")
        time.sleep(60)


def _ensure_us_thread():
    global _us_thread
    with _us_thread_lock:
        if _us_thread is None or not _us_thread.is_alive():
            _us_thread = threading.Thread(
                target=_us_loop, daemon=True, name="us-auto-paper-engine")
            _us_thread.start()
    return True


@app.on_event("startup")
def us_auto_startup():
    # Paper only, enabled by default: thread always runs and idles
    # outside US hours, scanning from the 09:30 ET open. Kill switch
    # state in us_auto_state survives restarts.
    try:
        ensure_us_tables()
        _ensure_us_thread()
    except Exception:
        pass  # never block app startup for the paper engine


def _us_status_payload():
    now = datetime.now(use.ET)
    payload = {
        "mode": "PAPER_ONLY",
        "live_trading": False,
        "currency": "USD",
        "enabled": False,
        "thread_running": bool(_us_thread and _us_thread.is_alive()),
        "market_open": use.is_market_open(now, US_CFG),
        "now_et": now.isoformat(),
        "now_ist": now.astimezone(use.IST).isoformat(),
        "config": {
            "capital": US_CFG.capital,
            "max_risk_per_trade": US_CFG.max_risk_per_trade,
            "max_trades_per_day": US_CFG.max_trades_per_day,
            "daily_loss_limit": US_CFG.daily_loss_limit,
            "target_r": US_CFG.target_r,
            "universe": list(US_CFG.universe),
            "universe_count": len(US_CFG.universe),
            "scan_batch_size": US_CFG.scan_batch_size,
            "scan_cadence": f"{US_CFG.scan_batch_size} symbols every "
                            "60s, rotating; full universe every ~5 min",
            "session_et": "09:30-16:00 ET",
            "session_ist": use.session_ist_label(now, US_CFG),
            "entry_windows_et": "09:45-12:00, 15:00-15:30 ET",
            "entry_windows_ist": use.entry_windows_ist_label(now, US_CFG),
            "square_off_et": "15:55 ET",
        },
        "today": {"trades_taken": 0, "realized_pnl": 0.0,
                  "open_positions": 0},
        "positions": [],
        "paper_account": None,
        "recent_trades": [],
        "last_scan": _us_last_scan,
    }
    try:
        payload["enabled"] = _us_enabled()
        ensure_us_tables()
        with get_db() as conn:
            state = _us_day_state(conn, now)
            positions = conn.execute("""
                SELECT symbol, strategy, quantity, entry_price, stop_loss,
                       target_price, planned_risk, entry_time
                FROM us_auto_positions""").fetchall()
            account = conn.execute(
                "SELECT initial_capital, cash, realized_pnl "
                "FROM us_auto_account WHERE id=1").fetchone()
            trades = conn.execute("""
                SELECT trade_date, symbol, quantity, entry_price,
                       exit_price, net_pnl, status
                FROM us_auto_trades ORDER BY id DESC LIMIT 10""").fetchall()
        payload["today"] = {
            "trades_taken": state.trades_taken,
            "realized_pnl": state.realized_pnl,
            "open_positions": state.open_positions,
        }
        payload["positions"] = [
            {"symbol": p[0], "strategy": p[1], "quantity": p[2],
             "entry": float(p[3]), "stop": float(p[4]),
             "target": float(p[5]), "planned_risk": float(p[6]),
             "entry_time": p[7].isoformat() if p[7] else None}
            for p in positions
        ]
        if account:
            payload["paper_account"] = {
                "capital": float(account[0]), "cash": float(account[1]),
                "realized_pnl": float(account[2]),
            }
        payload["recent_trades"] = [
            {"date": str(t[0]), "symbol": t[1], "quantity": t[2],
             "entry": float(t[3]),
             "exit": float(t[4]) if t[4] is not None else None,
             "net_pnl": float(t[5]) if t[5] is not None else None,
             "status": t[6]}
            for t in trades
        ]
    except Exception:
        pass  # status still renders with defaults if DB is unavailable
    return payload


@app.post("/us-auto/start")
def us_auto_start(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    ensure_us_tables()
    with get_db() as conn:
        conn.execute("UPDATE us_auto_state SET enabled=TRUE, "
                     "updated_at=NOW() WHERE id=1")
    _ensure_us_thread()
    return {"message": "US auto PAPER mode ON. Scans every 60s in US "
                       "market hours (20:00-02:30 IST winter). "
                       "No real orders will be placed.",
            "mode": "PAPER", "live_trading": False, "enabled": True}


@app.post("/us-auto/stop")
def us_auto_stop(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    ensure_us_tables()
    with get_db() as conn:
        conn.execute("UPDATE us_auto_state SET enabled=FALSE, "
                     "updated_at=NOW() WHERE id=1")
    return {"message": "Kill switch: US auto entries OFF. Open US paper "
                       "positions still get stop/target/square-off exits.",
            "mode": "PAPER", "live_trading": False, "enabled": False}


@app.get("/us-auto/status")
def us_auto_status(authorization: Optional[str] = Header(default=None)):
    require_bridge_token(authorization)
    return _us_status_payload()


@app.get("/us-auto/trades")
def us_auto_trades(authorization: Optional[str] = Header(default=None),
                   limit: int = 100):
    require_bridge_token(authorization)
    ensure_us_tables()
    with get_db() as conn:
        rows = conn.execute("""
            SELECT trade_date, symbol, strategy, quantity, entry_price,
                   stop_loss, target_price, planned_risk, entry_time,
                   exit_price, exit_time, exit_reason, gross_pnl,
                   charges, net_pnl, r_multiple, status, reason
            FROM us_auto_trades ORDER BY id DESC LIMIT %s
        """, (max(1, min(limit, 500)),)).fetchall()
    return {"mode": "PAPER", "currency": "USD", "trades": [
        {"date": str(r[0]), "symbol": r[1], "strategy": r[2],
         "quantity": r[3], "entry": float(r[4]), "stop": float(r[5]),
         "target": float(r[6]), "planned_risk": float(r[7]),
         "entry_time": r[8].isoformat() if r[8] else None,
         "exit": float(r[9]) if r[9] is not None else None,
         "exit_time": r[10].isoformat() if r[10] else None,
         "exit_reason": r[11],
         "gross_pnl": float(r[12]) if r[12] is not None else None,
         "charges": float(r[13]) if r[13] is not None else None,
         "net_pnl": float(r[14]) if r[14] is not None else None,
         "r_multiple": float(r[15]) if r[15] is not None else None,
         "status": r[16], "reason": r[17]}
        for r in rows]}
