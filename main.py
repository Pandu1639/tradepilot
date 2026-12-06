
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from datetime import datetime, timezone

app = FastAPI(title="TradePilot AI")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

INITIAL_CAPITAL = 1000.0

cash = INITIAL_CAPITAL
realized_pnl = 0.0
positions = {}
trades = []

class Order(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    quantity: int = Field(gt=0, le=100000)
    price: float = Field(gt=0, le=10000000)

@app.get("/")
def home():
    return {
        "app": "TradePilot AI",
        "status": "running"
    }

@app.get("/health")
def health():
    return {"status": "healthy"}

@app.get("/paper/status")
def paper_status():
    invested = sum(
        p["quantity"] * p["average_price"]
        for p in positions.values()
    )

    return {
        "capital": INITIAL_CAPITAL,
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "realized_pnl": round(realized_pnl, 2),
        "open_positions": len(positions),
        "mode": "PAPER",
        "live_trading": False
    }

@app.get("/paper/positions")
def get_positions():
    return {
        "positions": list(positions.values())
    }

@app.get("/paper/trades")
def get_trades():
    return {
        "trades": trades
    }

@app.post("/paper/buy")
def paper_buy(order: Order):
    global cash

    symbol = order.symbol.upper().strip()
    cost = order.quantity * order.price

    if cost > cash:
        raise HTTPException(
            status_code=400,
            detail="Insufficient virtual cash"
        )

    old = positions.get(symbol)

    if old:
        new_quantity = old["quantity"] + order.quantity
        new_average = (
            old["quantity"] * old["average_price"] + cost
        ) / new_quantity
    else:
        new_quantity = order.quantity
        new_average = order.price

    positions[symbol] = {
        "symbol": symbol,
        "quantity": new_quantity,
        "average_price": round(new_average, 2)
    }

    cash -= cost

    trade = {
        "symbol": symbol,
        "side": "BUY",
        "quantity": order.quantity,
        "price": order.price,
        "total": round(cost, 2),
        "time": datetime.now(timezone.utc).isoformat(),
        "mode": "PAPER"
    }

    trades.insert(0, trade)

    return {
        "message": "Paper BUY successful",
        "trade": trade,
        "cash": round(cash, 2)
    }

@app.post("/paper/sell")
def paper_sell(order: Order):
    global cash, realized_pnl

    symbol = order.symbol.upper().strip()
    position = positions.get(symbol)

    if not position or order.quantity > position["quantity"]:
        raise HTTPException(
            status_code=400,
            detail="Insufficient virtual shares"
        )

    proceeds = order.quantity * order.price
    profit = (
        order.price - position["average_price"]
    ) * order.quantity

    cash += proceeds
    realized_pnl += profit

    position["quantity"] -= order.quantity

    if position["quantity"] == 0:
        del positions[symbol]

    trade = {
        "symbol": symbol,
        "side": "SELL",
        "quantity": order.quantity,
        "price": order.price,
        "total": round(proceeds, 2),
        "realized_pnl": round(profit, 2),
        "time": datetime.now(timezone.utc).isoformat(),
        "mode": "PAPER"
    }

    trades.insert(0, trade)

    return {
        "message": "Paper SELL successful",
        "trade": trade,
        "cash": round(cash, 2),
        "realized_pnl": round(realized_pnl, 2)
    }

@app.get("/paper/test")
def paper_test():
    return {
        "signal": "WAIT",
        "reason": "Paper trading engine ready",
        "mode": "PAPER"
    }
