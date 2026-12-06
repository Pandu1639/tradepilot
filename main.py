
from fastapi import FastAPI

app = FastAPI(title="TradePilot AI")

@app.get("/")
def home():
    return {
        "app": "TradePilot AI",
        "status": "running",
        "mode": "PAPER",
        "capital": 1000
    }

@app.get("/health")
def health():
    return {"status": "healthy"}

@app.get("/paper/status")
def paper_status():
    return {
        "capital": 1000,
        "mode": "PAPER",
        "live_trading": False,
        "message": "Paper trading system ready"
    }
