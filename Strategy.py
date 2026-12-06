
def ema(values, period):
    multiplier = 2 / (period + 1)
    result = values[0]

    for price in values[1:]:
        result = (price * multiplier) + (
            result * (1 - multiplier)
        )

    return result


def analyze_market(candles):
    if len(candles) < 25:
        return {
            "signal": "WAIT",
            "reason": "Need at least 25 candles"
        }

    closes = [float(c["close"]) for c in candles]

    fast = ema(closes[-25:], 9)
    slow = ema(closes[-25:], 21)

    if fast > slow:
        signal = "BUY"
        reason = "EMA bullish trend"
    elif fast < slow:
        signal = "SELL"
        reason = "EMA bearish trend"
    else:
        signal = "WAIT"
        reason = "No clear trend"

    return {
        "signal": signal,
        "reason": reason,
        "last_price": closes[-1],
        "ema_9": round(fast, 2),
        "ema_21": round(slow, 2),
        "mode": "PAPER_ONLY"
    }
