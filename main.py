
from fastapi import FastAPI

app = FastAPI(title="TradePilot AI")

@app.get("/")
def home():
    return {"app": "TradePilot AI", "status": "running"}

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

@app.get("/paper/test")
def paper_test():
    return {
        "signal": "WAIT",
        "reason": "Backend test successful",
        "mode": "PAPER"
    }
