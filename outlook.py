"""2-month spot outlook (/top20): ranks liquid coins on daily candles, BTC-relative strength and news.

A score means "more conditions line up today". It is NOT a probability and nothing here can know that a
coin will pump. Price ranges come from each coin's own volatility over 60 days; they are not forecasts.
Pure functions only - bot.py supplies the data.
"""
import math
from datetime import date

HORIZON = 60          # days
MIN_BARS = 90

# Dated events that headlines can miss: (coin, date, score points, text). Past dates are ignored.
# Checked 23 Dec 2026 on third-party calendars - verify and update these by hand.
EVENTS = [
    ("ONDO", date(2027, 1, 18), -20, "very large token unlock (about a third of market cap)"),
    ("STRK", date(2027, 1, 15), -5, "token unlock (about 1.7% of supply)"),
    ("ENA", date(2027, 1, 5), -3, "token unlock (about 0.7% of supply)"),
    ("SOL", date(2027, 2, 15), 4, "post-quantum finality upgrade targeted for February (may slip)"),
]

PEGGED = {"RLUSD", "USDG", "PYUSD", "USDD", "BFUSD", "USDF", "GHO", "USD0", "EURC", "U"}


def _rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    down = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    return 100.0 if down == 0 else 100 - 100 / (1 + up / down)


def _ret(close, days):
    return (close.iloc[-1] / close.iloc[-1 - days] - 1) * 100


def metrics(df):
    """Numbers from CLOSED daily candles. None if history is too short or the coin does not move (pegged)."""
    if df is None or len(df) < MIN_BARS:
        return None
    c, v = df["close"], df["volume"]
    sigma = float((c / c.shift()).apply(math.log).tail(60).std())
    if not sigma or math.isnan(sigma) or sigma < 0.008:
        return None
    window = df.tail(180)
    return {
        "close": float(c.iloc[-1]), "sigma": sigma, "rsi": float(_rsi(c)),
        "ema50": float(c.ewm(span=50, adjust=False).mean().iloc[-1]),
        "ema200": float(c.ewm(span=200, adjust=False).mean().iloc[-1]) if len(df) >= 200 else None,
        "ret30": float(_ret(c, 30)), "ret60": float(_ret(c, 60)),
        "vol_ratio": float(v.tail(7).mean() / max(v.tail(37).head(30).mean(), 1e-12)),
        "high": float(window["high"].max()), "low30": float(df["low"].tail(30).min()),
    }


def score(coin, m, btc, pos=(), neg=(), today=None):
    """0-100 score plus plain-English reasons and risks."""
    today = today or date.today()
    pts, why, risks = 40, [], []

    def add(n, text):
        nonlocal pts
        pts += n
        (why if n > 0 else risks).append(text)

    p = m["close"]
    if p > m["ema50"]:
        add(12, "price is above its 50-day average (medium trend up)")
    else:
        add(-12, "price is below its 50-day average (trend still down)")
    if m["ema200"]:
        if p > m["ema200"]:
            add(8, "above the 200-day average (long trend up)")
        else:
            add(-6, "below the 200-day average (long trend down)")
    rel30, rel60 = m["ret30"] - btc["ret30"], m["ret60"] - btc["ret60"]
    if rel30 > 3:
        add(10, f"beat BTC by {rel30:.0f}% over 30 days")
    elif rel30 < -5:
        add(-8, f"lagged BTC by {-rel30:.0f}% over 30 days")
    if rel60 > 5:
        add(8, f"beat BTC by {rel60:.0f}% over 60 days")
    if m["vol_ratio"] >= 1.3:
        add(8, f"volume is {m['vol_ratio']:.1f}x its earlier average")
    elif m["vol_ratio"] < 0.6:
        add(-5, "volume is drying up")
    if 45 <= m["rsi"] <= 65:
        add(8, f"daily RSI {m['rsi']:.0f} (healthy, not overheated)")
    elif m["rsi"] > 75:
        add(-12, f"daily RSI {m['rsi']:.0f} (overheated)")
    if m["ret30"] > 60:
        add(-15, f"already up {m['ret30']:.0f}% in 30 days - late entry")
    if m["sigma"] > 0.07:
        add(-8, "very volatile: large swings both ways")
    for tag, n in pos:
        add(n, f"news: {tag}")
    for tag, n in neg:
        add(n, f"news: {tag}")
    for sym, when, n, text in EVENTS:
        if sym == coin and 0 <= (when - today).days <= HORIZON:
            add(n, f"{when:%d %b}: {text}")
    return max(0, min(100, pts)), why, risks


def ranges(price, m):
    """60-day price levels. About a 1-standard-deviation move for this coin, not a prediction."""
    move = m["sigma"] * math.sqrt(HORIZON)
    up = price * math.exp(move)
    old_high = m["high"] if price * 1.05 < m["high"] < up else None
    stop = max(min(m["low30"] * 0.97, price * 0.92), price * 0.75)   # 8% to 25% below
    return {"bull": up, "flat_low": price * math.exp(-move / 3), "flat_high": price * math.exp(move / 3),
            "bear": price * math.exp(-move), "stop": stop, "resistance": old_high}


def verdict(total, price, m, btc):
    btc_down = btc["close"] < btc["ema50"]
    if total >= 65 and price > m["ema50"] and m["rsi"] <= 72:
        return ("SMALL SPOT BUY, in parts (BTC trend is weak)" if btc_down else "SPOT CANDIDATE, buy in parts")
    return "WATCH ONLY - wait for a better setup"


def allocate(rows, budget, btc, max_coins=5, min_order=10.0):
    """Split a spot budget. Returns (plan, cash, passed). Weak BTC trend = only half is used.
    If NO coin passes the checks, the 3 best ranked get a smaller, higher-risk split (30%), passed=False."""
    picks = [r for r in rows if not r["verdict"].startswith("WATCH")]
    passed = bool(picks)
    if passed:
        share = 0.5 if btc["close"] < btc["ema50"] else 0.8
    else:
        picks, share, max_coins = rows, 0.3, 3
    deploy = budget * share
    if deploy < min_order <= budget:
        deploy = min_order                       # smallest possible order
    picks = picks[:min(max_coins, int(deploy // min_order))]
    if not picks:
        return [], budget, passed
    weights = [r["score"] / r["sigma"] for r in picks]
    amounts = [min(w / sum(weights), 0.30) * deploy for w in weights]
    if min(amounts) < min_order:                 # small budget: equal parts, each a valid order
        amounts = [deploy / len(picks)] * len(picks)
    plan = []
    for r, usd in zip(picks, amounts):
        usd = math.floor(usd * 100) / 100
        plan.append({"coin": r["coin"], "usd": usd, "qty": usd / r["price"],
                     "price": r["price"], "stop": r["levels"]["stop"],
                     "loss": usd * (1 - r["levels"]["stop"] / r["price"])})
    return plan, budget - sum(x["usd"] for x in plan), passed
