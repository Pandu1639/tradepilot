
from fastapi import FastAPI
from pydantic import BaseModel
from strategy import analyze_market

app = FastAPI(title="TradePilot AI")

class Candle(BaseModel):
    close: float

class AnalysisRequest(BaseModel):
    candles: list[Candle]

@app.get("/")
def home():
    return {
        "app": "TradePilot AI",
        "status": "running",
        "mode": "PAPER"
    }

@app.get("/health")
def health():
    return {"status": "healthy"}

@app.get("/paper/status")
def paper_status():
    return {
        "capital": 1000,
        "mode": "PAPER",
        "live_trading": False
    }

@app.post("/paper/analyze")
def paper_analyze(request: AnalysisRequest):
    candles = [
        {"close": candle.close}
        for candle in request.candles
    ]
    return analyze_market(candles)

@app.get("/paper/test")
def paper_test():
    candles = [
        {"close": 100 + i}
        for i in range(25)
    ]
    return analyze_market(candles)
