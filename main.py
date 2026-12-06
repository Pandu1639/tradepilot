
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="TradePilot AI")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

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
