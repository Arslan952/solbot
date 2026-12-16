"""
smc.py - shared market-analysis engine used by BOTH bots (pure pandas/numpy, no Telegram, no network).

Every function takes plain candle data (DataFrame with time, open, high, low, close, volume) or plain
numbers and returns plain dicts / lists, so it can be unit-tested without any exchange.
Pass CLOSED candles only (drop the still-forming last candle before calling).

Contents
  1. Market structure   : swings, HH/HL/LH/LL, BOS vs CHoCH
  2. Liquidity          : buy-side / sell-side pools, sweeps vs genuine breakouts, stop hunts, inducement
  3. Smart-money zones  : order blocks, fair value gaps, premium/discount, OTE, confluence score
  4. Order flow         : CVD (real or estimated), volume profile / POC, absorption / exhaustion,
                          order-book metrics, market-vs-limit cost
  5. Perpetual futures  : funding, open interest, long/short ratio, liquidation cascades, combined read
  6. Context            : ATR / volatility, regimes, Fibonacci, VWAP / anchored VWAP, multi-timeframe
  7. Risk maths         : position size, R:R, expectancy, drawdown, risk of ruin, leverage / liquidation
"""
import math

import numpy as np
import pandas as pd

COLS = ["time", "open", "high", "low", "close", "volume"]


# ============================================================
# helpers
# ============================================================

def fmt_p(p):
    """Price formatter that works for BTC (65,000) and for micro-caps (0.00001234)."""
    if p is None or (isinstance(p, float) and math.isnan(p)):
        return "n/a"
    p = float(p)
    if abs(p) >= 1000:
        return f"{p:,.1f}"
    if abs(p) >= 10:
        return f"{p:,.2f}"
    if abs(p) >= 1:
        return f"{p:.4f}"
    if abs(p) >= 0.01:
        return f"{p:.5f}"
    return f"{p:.8f}"


def pct_chg(new, old):
    if old in (None, 0) or new is None:
        return None
    return (new - old) / old * 100


def prep(df):
    d = df[COLS].copy()
    for c in COLS:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    return d.dropna().reset_index(drop=True)


def atr_series(d, n=14):
    pc = d["close"].shift()
    tr = pd.concat([d["high"] - d["low"], (d["high"] - pc).abs(), (d["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def last_atr(d):
    a = atr_series(d)
    v = float(a.iloc[-1]) if len(a) else 0.0
    return v if v > 0 else max(float(d["close"].iloc[-1]) * 0.002, 1e-12)


def vol_ratio(d, i, n=20):
    lo = max(0, i - n)
    base = float(d["volume"].iloc[lo:i].mean()) if i > lo else 0.0
    return float(d["volume"].iloc[i]) / base if base > 0 else 1.0


# ============================================================
# 1. MARKET STRUCTURE
# ============================================================

def find_swings(d, left=3, right=3):
    """Fractal swing highs/lows. A swing is only 'confirmed' `right` bars after it forms."""
    h, l = d["high"].values, d["low"].values
    out = []
    for i in range(left, len(d) - right):
        wh, wl = h[i - left:i + right + 1], l[i - left:i + right + 1]
        # highest high of the window; on an exact tie the FIRST candle wins (so equal highs never duplicate)
        if h[i] >= wh.max() and (wh[:left] < h[i]).all():
            out.append({"i": i, "kind": "H", "price": float(h[i]), "conf": i + right})
        if l[i] <= wl.min() and (wl[:left] > l[i]).all():
            out.append({"i": i, "kind": "L", "price": float(l[i]), "conf": i + right})
    return sorted(out, key=lambda s: (s["i"], s["kind"]))


def label_swings(swings, eq_tol=0.0):
    """HH / LH for swing highs, HL / LL for swing lows (EQH / EQL when equal within eq_tol)."""
    last = {"H": None, "L": None}
    out = []
    for s in swings:
        prev = last[s["kind"]]
        if prev is None:
            lab = None
        elif abs(s["price"] - prev["price"]) <= eq_tol:
            lab = "EQH" if s["kind"] == "H" else "EQL"
        elif s["kind"] == "H":
            lab = "HH" if s["price"] > prev["price"] else "LH"
        else:
            lab = "HL" if s["price"] > prev["price"] else "LL"
        s2 = dict(s, label=lab)
        last[s["kind"]] = s2
        out.append(s2)
    return out


def structure_state(d, left=3, right=3):
    """Swings + HH/HL/LH/LL + Break of Structure (BOS) vs Change of Character (CHoCH).

    BOS   = a candle CLOSES beyond the last swing in the direction of the current trend (continuation).
    CHoCH = a candle CLOSES beyond the last swing AGAINST the current trend (first sign of reversal).
    Wick-only pokes do not count (see classify_breaks for those).
    """
    d = prep(d)
    if len(d) < left + right + 5:
        return {"trend": "RANGE", "swings": [], "events": [], "sequence": [], "last_high": None,
                "last_low": None, "protected": None, "atr": last_atr(d) if len(d) else 0.0}
    atr = last_atr(d)
    swings = label_swings(find_swings(d, left, right), eq_tol=0.1 * atr)
    by_conf = {}
    for s in swings:
        by_conf.setdefault(s["conf"], []).append(s)

    cur_h = cur_l = None
    trend, events = None, []
    closes = d["close"].values
    for k in range(len(d)):
        for s in by_conf.get(k, []):
            if s["kind"] == "H":
                cur_h = dict(s, broken=False)
            else:
                cur_l = dict(s, broken=False)
        c = closes[k]
        if cur_h and not cur_h["broken"] and c > cur_h["price"]:
            cur_h["broken"] = True
            kind = "BOS" if trend in (None, "UP") else "CHoCH"
            trend = "UP"
            events.append({"type": kind, "dir": "up", "level": cur_h["price"], "i": k,
                           "time": float(d["time"].iloc[k]), "from_i": cur_h["i"]})
        elif cur_l and not cur_l["broken"] and c < cur_l["price"]:
            cur_l["broken"] = True
            kind = "BOS" if trend in (None, "DOWN") else "CHoCH"
            trend = "DOWN"
            events.append({"type": kind, "dir": "down", "level": cur_l["price"], "i": k,
                           "time": float(d["time"].iloc[k]), "from_i": cur_l["i"]})

    for e in events:
        e["bars_ago"] = len(d) - 1 - e["i"]
    labeled = [s for s in swings if s["label"]]
    last_high = next((s for s in reversed(swings) if s["kind"] == "H"), None)
    last_low = next((s for s in reversed(swings) if s["kind"] == "L"), None)
    protected = None
    if trend == "UP" and last_low:
        protected = {"side": "low", "price": last_low["price"]}
    elif trend == "DOWN" and last_high:
        protected = {"side": "high", "price": last_high["price"]}
    return {"trend": trend or "RANGE", "swings": swings, "events": events,
            "sequence": [s["label"] for s in labeled][-8:], "last_high": last_high, "last_low": last_low,
            "protected": protected, "atr": atr}


def structure_lines(st, price):
    L = []
    trend = st["trend"]
    icon = {"UP": "🟢", "DOWN": "🔴"}.get(trend, "⚪")
    word = {"UP": "UPTREND (higher highs + higher lows)", "DOWN": "DOWNTREND (lower highs + lower lows)",
            "RANGE": "NO CLEAR STRUCTURE (range / not enough swings)"}[trend]
    L.append(f"{icon} Structure: {word}")
    if st["sequence"]:
        L.append("Swing sequence (oldest → newest): " + " → ".join(st["sequence"]))
    if st["last_high"]:
        L.append(f"Last swing high {fmt_p(st['last_high']['price'])} ({st['last_high'].get('label') or 'first'}) | "
                 f"last swing low {fmt_p(st['last_low']['price']) if st['last_low'] else 'n/a'} "
                 f"({(st['last_low'] or {}).get('label') or 'first'})")
    if st["protected"]:
        pr = st["protected"]
        L.append(f"Protected {pr['side']}: {fmt_p(pr['price'])} - a candle CLOSE "
                 f"{'below' if pr['side'] == 'low' else 'above'} it would be a CHoCH (trend change warning).")
    ev = st["events"][-3:]
    if ev:
        L.append("Recent structure events:")
        for e in reversed(ev):
            word = ("Break of Structure (trend continues)" if e["type"] == "BOS"
                    else "CHANGE OF CHARACTER (possible reversal)")
            L.append(f"• {e['type']} {e['dir'].upper()} at {fmt_p(e['level'])} - {word}, {e['bars_ago']} candles ago")
    else:
        L.append("No structure break confirmed yet.")
    return L


# ============================================================
# 2. LIQUIDITY
# ============================================================

def liquidity_pools(d, left=3, right=3, tol_atr=0.15, lookback=250):
    """Buy-side liquidity (BSL) rests above swing/equal highs, sell-side liquidity (SSL) below swing/equal lows.
    Returns pools with `swept` set when price has already traded through them."""
    d = prep(d).iloc[-lookback:].reset_index(drop=True)
    if len(d) < 20:
        return []
    atr = last_atr(d)
    tol = max(tol_atr * atr, float(d["close"].iloc[-1]) * 0.0005)
    sw = find_swings(d, left, right)
    price = float(d["close"].iloc[-1])
    pools = []
    for kind, side in (("H", "BSL"), ("L", "SSL")):
        pts = sorted([s for s in sw if s["kind"] == kind], key=lambda s: s["price"])
        clusters = []
        for s in pts:
            if clusters and abs(s["price"] - clusters[-1]["price"]) <= tol:
                c = clusters[-1]
                c["touches"] += 1
                c["sum"] += s["price"]
                c["price"] = c["sum"] / c["touches"]
                c["i"] = max(c["i"], s["i"])
                c["first_i"] = min(c["first_i"], s["i"])
            else:
                clusters.append({"price": s["price"], "sum": s["price"], "touches": 1, "i": s["i"], "first_i": s["i"]})
        for c in clusters:
            after = d.iloc[c["i"] + 1:]
            if side == "BSL":
                hit = after[after["high"] > c["price"] + 0.02 * atr]
            else:
                hit = after[after["low"] < c["price"] - 0.02 * atr]
            swept_i = int(hit.index[0]) if len(hit) else None
            pools.append({"side": side, "price": c["price"], "touches": c["touches"], "i": c["i"],
                          "equal": c["touches"] >= 2, "swept": swept_i is not None, "swept_i": swept_i,
                          "dist_pct": (c["price"] - price) / price * 100,
                          "bars_ago": len(d) - 1 - c["i"]})
    return pools


def classify_breaks(d, pools, lookback=40, reclaim_bars=3):
    """For every pool that price traded through recently: was it a SWEEP (liquidity grab that snapped back)
    or a GENUINE BREAKOUT (closed beyond, held, with volume)?"""
    d = prep(d)
    n = len(d)
    if n < 30:
        return []
    atr = last_atr(d)
    out = []
    for p in pools:
        if not p["swept"] or p["swept_i"] is None:
            continue
        # pools were computed on a trailing window; map the index back onto d
        off = n - min(n, 250)
        j = p["swept_i"] + off
        if n - 1 - j > lookback or j >= n:
            continue
        lvl, bsl = p["price"], p["side"] == "BSL"
        row = d.iloc[j]
        wick_ext = (row["high"] - lvl) if bsl else (lvl - row["low"])
        close_beyond = (row["close"] > lvl) if bsl else (row["close"] < lvl)
        vr = vol_ratio(d, j)
        nxt = d.iloc[j + 1:j + 1 + reclaim_bars]
        reclaimed = bool(len(nxt)) and ((nxt["close"] <= lvl).any() if bsl else (nxt["close"] >= lvl).any())
        if bsl:
            held = len(nxt) >= 2 and (nxt["close"].iloc[:2] > lvl).all() and nxt["low"].min() > lvl - 0.3 * atr
        else:
            held = len(nxt) >= 2 and (nxt["close"].iloc[:2] < lvl).all() and nxt["high"].max() < lvl + 0.3 * atr
        margin = ((row["close"] - lvl) if bsl else (lvl - row["close"])) / atr
        if not close_beyond:
            kind, why = "SWEEP", "wick through the level, candle closed back inside = stops grabbed, price rejected"
        elif reclaimed:
            kind, why = "FAKE BREAKOUT", "closed beyond but price came back inside within a few candles = trap"
        elif held and margin >= 0.1 and vr >= 1.2:
            kind, why = "GENUINE BREAKOUT", "closed beyond, held on the next candles, volume above average"
        elif held and margin >= 0.1:
            kind, why = "BREAKOUT (weak volume)", "closed beyond and held, but volume was not convincing"
        else:
            kind, why = "UNCONFIRMED", "closed beyond but there are not enough follow-up candles yet"
        out.append({"kind": kind, "why": why, "side": p["side"], "level": lvl, "i": j, "bars_ago": n - 1 - j,
                    "wick_ext_atr": wick_ext / atr, "vol_ratio": vr, "equal": p["equal"], "touches": p["touches"]})
    return sorted(out, key=lambda x: x["bars_ago"])


def stop_hunts(d, breaks, displacement_atr=1.0, within=5):
    """A sweep / fake breakout that is followed by a strong move the OTHER way = a stop hunt."""
    d = prep(d)
    atr = last_atr(d)
    hunts = []
    for b in breaks:
        if b["kind"] not in ("SWEEP", "FAKE BREAKOUT"):
            continue
        seg = d.iloc[b["i"] + 1:b["i"] + 1 + within]
        if seg.empty:
            continue
        ref = float(d["close"].iloc[b["i"]])
        move = (ref - float(seg["low"].min())) if b["side"] == "BSL" else (float(seg["high"].max()) - ref)
        if move >= displacement_atr * atr:
            hunts.append(dict(b, direction="bearish" if b["side"] == "BSL" else "bullish", move_atr=move / atr))
    return hunts


def inducement(d, st, left=1, right=1):
    """Heuristic: a MINOR swing inside the pullback that price takes out (wick) and reclaims.
    It 'induces' traders to enter early; the real zone is usually deeper."""
    d = prep(d)
    if st["trend"] not in ("UP", "DOWN") or len(d) < 20:
        return []
    anchor = st["last_high"] if st["trend"] == "UP" else st["last_low"]
    if not anchor:
        return []
    start = anchor["i"] + 1
    seg = d.iloc[start:]
    if len(seg) < 4:
        return []
    mins = find_swings(seg.reset_index(drop=True), left, right)
    kind = "L" if st["trend"] == "UP" else "H"
    out = []
    for s in mins:
        if s["kind"] != kind:
            continue
        gi = start + s["i"]
        after = d.iloc[gi + right + 1:]
        if after.empty:
            continue
        if kind == "L":
            taken = after[(after["low"] < s["price"]) & (after["close"] > s["price"])]
            broken = bool((after["close"] < s["price"]).any())
        else:
            taken = after[(after["high"] > s["price"]) & (after["close"] < s["price"])]
            broken = bool((after["close"] > s["price"]).any())
        if broken and not len(taken):
            continue                                    # already closed through: a broken level, not a pending trap
        out.append({"level": s["price"], "i": gi, "taken": len(taken) > 0,
                    "dir": "bullish" if st["trend"] == "UP" else "bearish",
                    "bars_ago": len(d) - 1 - (int(taken.index[0]) if len(taken) else gi)})
    return out[-3:]


def liquidity_lines(price, pools, breaks, hunts, ind):
    L = []
    open_p = [p for p in pools if not p["swept"]]
    above = sorted([p for p in open_p if p["side"] == "BSL" and p["price"] > price], key=lambda p: p["price"])[:3]
    below = sorted([p for p in open_p if p["side"] == "SSL" and p["price"] < price], key=lambda p: -p["price"])[:3]
    L.append("Buy-side liquidity (stops above - magnets for price going UP):")
    L += [f"• {fmt_p(p['price'])} ({p['dist_pct']:+.2f}%) " + (f"equal highs x{p['touches']}" if p["equal"] else "swing high")
          for p in above] or ["• none visible above"]
    L.append("Sell-side liquidity (stops below - magnets for price going DOWN):")
    L += [f"• {fmt_p(p['price'])} ({p['dist_pct']:+.2f}%) " + (f"equal lows x{p['touches']}" if p["equal"] else "swing low")
          for p in below] or ["• none visible below"]
    if breaks:
        L.append("Recent level breaks:")
        for b in breaks[:3]:
            L.append(f"• {b['kind']} of {b['side']} {fmt_p(b['level'])} {b['bars_ago']} candles ago - {b['why']}")
    if hunts:
        h = hunts[0]
        L.append(f"🎯 Stop hunt: {h['direction'].upper()} - level {fmt_p(h['level'])} was swept, then price moved "
                 f"{h['move_atr']:.1f} ATR the other way ({h['bars_ago']} candles ago).")
    taken = [i for i in ind if i["taken"]]
    pending = [i for i in ind if not i["taken"]]
    if taken:
        i = taken[-1]
        L.append(f"🪤 Inducement taken: minor {'low' if i['dir'] == 'bullish' else 'high'} {fmt_p(i['level'])} was swept "
                 "and reclaimed - early entries were trapped; the deeper zone is the real one.")
    elif pending:
        i = pending[-1]
        L.append(f"🪤 Inducement level to watch: minor {'low' if i['dir'] == 'bullish' else 'high'} at {fmt_p(i['level'])} "
                 "(not swept yet) - do not treat it as safe support/resistance.")
    return L


# ============================================================
# 3. SMART-MONEY ZONES
# ============================================================

def order_blocks(d, st, max_age=200):
    """Order block = the last opposite candle before the move that broke structure.
    status: fresh (untouched) / tested (price returned into it) / broken (closed through it)."""
    d = prep(d)
    n = len(d)
    atr = last_atr(d)
    obs = []
    for e in st["events"]:
        k = e["i"]
        if n - 1 - k > max_age:
            continue
        lo_i = max(0, k - 25)
        seg = d.iloc[lo_i:k + 1]
        if e["dir"] == "up":
            s = int(seg["low"].idxmin())
            cand = None
            for j in range(min(s + 1, k), max(s - 6, -1), -1):
                if d["close"].iloc[j] < d["open"].iloc[j]:
                    cand = j
                    break
            if cand is None:
                continue
            move = float(d["high"].iloc[cand:k + 1].max()) - float(d["high"].iloc[cand])
            side = "bullish"
        else:
            s = int(seg["high"].idxmax())
            cand = None
            for j in range(min(s + 1, k), max(s - 6, -1), -1):
                if d["close"].iloc[j] > d["open"].iloc[j]:
                    cand = j
                    break
            if cand is None:
                continue
            move = float(d["low"].iloc[cand]) - float(d["low"].iloc[cand:k + 1].min())
            side = "bearish"
        if move < 1.2 * atr:                       # the move away must be impulsive
            continue
        top, bot = float(d["high"].iloc[cand]), float(d["low"].iloc[cand])
        after = d.iloc[k + 1:]
        if side == "bullish":
            broken = (after["close"] < bot).any()
            tested = (after["low"] <= top).any()
        else:
            broken = (after["close"] > top).any()
            tested = (after["high"] >= bot).any()
        obs.append({"side": side, "top": top, "bottom": bot, "mid": (top + bot) / 2, "i": cand, "event": e["type"],
                    "status": "broken" if broken else "tested" if tested else "fresh",
                    "impulse_atr": move / atr, "bars_ago": n - 1 - cand})
    return obs


def fair_value_gaps(d, min_gap_atr=0.25, max_age=150):
    """3-candle imbalance. Bullish FVG: low[i+1] > high[i-1]. Bearish: high[i+1] < low[i-1]."""
    d = prep(d)
    n = len(d)
    if n < 10:
        return []
    atr = last_atr(d)
    h, l = d["high"].values, d["low"].values
    out = []
    for i in range(1, n - 1):
        if n - 1 - i > max_age:
            continue
        if l[i + 1] > h[i - 1] and (l[i + 1] - h[i - 1]) >= min_gap_atr * atr:
            lo, hi, side = float(h[i - 1]), float(l[i + 1]), "bullish"
            later = d.iloc[i + 2:]
            filled = min(1.0, max(0.0, (hi - float(later["low"].min())) / (hi - lo))) if len(later) else 0.0
        elif h[i + 1] < l[i - 1] and (l[i - 1] - h[i + 1]) >= min_gap_atr * atr:
            lo, hi, side = float(h[i + 1]), float(l[i - 1]), "bearish"
            later = d.iloc[i + 2:]
            filled = min(1.0, max(0.0, (float(later["high"].max()) - lo) / (hi - lo))) if len(later) else 0.0
        else:
            continue
        out.append({"side": side, "top": hi, "bottom": lo, "mid": (hi + lo) / 2, "i": i, "filled": filled,
                    "status": "unfilled" if filled <= 0.0 else "filled" if filled >= 1.0 else "partial",
                    "size_atr": (hi - lo) / atr, "bars_ago": n - 1 - i})
    return out


def premium_discount(d, st):
    """Dealing range from the STRUCTURE, not from the latest small wiggle:
       uptrend   -> swing low that started the last leg  →  last swing high
       downtrend -> last swing low  ←  swing high that started that leg
       range     -> highest high / lowest low of the last few swings
    Above 50% = premium, below = discount. OTE = 62-79% retracement of that leg."""
    price = float(d["close"].iloc[-1])
    sw = st["swings"]
    highs = [s for s in sw if s["kind"] == "H"]
    lows = [s for s in sw if s["kind"] == "L"]
    if not highs or not lows:
        return None
    if st["trend"] == "UP":
        hi_s = highs[-1]
        before = [s for s in lows if s["i"] < hi_s["i"]]
        lo_s = before[-1] if before else lows[-1]
    elif st["trend"] == "DOWN":
        lo_s = lows[-1]
        before = [s for s in highs if s["i"] < lo_s["i"]]
        hi_s = before[-1] if before else highs[-1]
    else:
        recent = sw[-4:]
        rh = [s for s in recent if s["kind"] == "H"] or highs[-1:]
        rl = [s for s in recent if s["kind"] == "L"] or lows[-1:]
        hi_s, lo_s = max(rh, key=lambda s: s["price"]), min(rl, key=lambda s: s["price"])
    hi, lo = hi_s["price"], lo_s["price"]
    if hi <= lo:
        return None
    rng = hi - lo
    pos = (price - lo) / rng
    leg_up = lo_s["i"] < hi_s["i"]                      # low first, then high = an up-leg
    if leg_up:
        ote = (hi - 0.79 * rng, hi - 0.62 * rng)
        mid = hi - 0.705 * rng
    else:
        ote = (lo + 0.62 * rng, lo + 0.79 * rng)
        mid = lo + 0.705 * rng
    return {"high": hi, "low": lo, "eq": (hi + lo) / 2, "pos": pos, "zone": "PREMIUM" if pos > 0.5 else "DISCOUNT",
            "leg": "up" if leg_up else "down", "ote_low": min(ote), "ote_high": max(ote), "ote_mid": mid,
            "in_ote": min(ote) <= price <= max(ote)}


def smc_confluence(price, st, pools, breaks, obs, fvgs, pd_info):
    """How many smart-money conditions line up for a LONG and for a SHORT idea? (0-6 each)"""
    res = {}
    for side in ("LONG", "SHORT"):
        want = "up" if side == "LONG" else "down"
        pts, notes = 0, []
        if st["trend"] == ("UP" if side == "LONG" else "DOWN"):
            pts += 1
            notes.append("structure trend agrees")
        elif st["events"] and st["events"][-1]["type"] == "CHoCH" and st["events"][-1]["dir"] == want:
            pts += 1
            notes.append("fresh CHoCH in this direction")
        swept = [b for b in breaks if b["kind"] in ("SWEEP", "FAKE BREAKOUT")
                 and ((side == "LONG" and b["side"] == "SSL") or (side == "SHORT" and b["side"] == "BSL"))]
        if swept:
            pts += 1
            notes.append("opposite-side liquidity was swept")
        if st["events"] and st["events"][-1]["dir"] == want and st["events"][-1]["bars_ago"] <= 40:
            pts += 1
            notes.append(f"recent {st['events'][-1]['type']} {want}")
        if pd_info:
            if (side == "LONG" and pd_info["zone"] == "DISCOUNT") or (side == "SHORT" and pd_info["zone"] == "PREMIUM"):
                pts += 1
                notes.append(f"price is in {pd_info['zone'].lower()}")
            if pd_info["in_ote"] and pd_info.get("leg") == ("up" if side == "LONG" else "down"):
                pts += 1
                notes.append("price is inside the OTE zone")
        near = [o for o in obs if o["status"] != "broken" and o["side"] == ("bullish" if side == "LONG" else "bearish")
                and abs(price - o["mid"]) / price < 0.02]
        near += [f for f in fvgs if f["status"] != "filled" and f["side"] == ("bullish" if side == "LONG" else "bearish")
                 and f["bottom"] - 0.002 * price <= price <= f["top"] + 0.002 * price]
        if near:
            pts += 1
            notes.append("price is at an unmitigated order block / FVG")
        grade = "A+" if pts >= 5 else "B" if pts >= 3 else "weak"
        res[side] = {"score": pts, "grade": grade, "notes": notes}
    return res


def smc_lines(price, obs, fvgs, pd_info, conf):
    L = []
    if pd_info:
        L.append(f"Dealing range {fmt_p(pd_info['low'])} → {fmt_p(pd_info['high'])} | equilibrium {fmt_p(pd_info['eq'])}")
        L.append(f"Price at {pd_info['pos'] * 100:.0f}% of the range = {pd_info['zone']} "
                 f"({'buy zone for longs' if pd_info['zone'] == 'DISCOUNT' else 'sell zone for shorts'})")
        L.append(f"OTE ({pd_info['leg']}-leg retracement 62-79%): {fmt_p(pd_info['ote_low'])} - {fmt_p(pd_info['ote_high'])}"
                 f" (sweet spot {fmt_p(pd_info['ote_mid'])})" + ("  ← PRICE IS INSIDE" if pd_info["in_ote"] else ""))
    live = [o for o in obs if o["status"] != "broken"]
    live = sorted(live, key=lambda o: abs(price - o["mid"]))[:3]
    L.append("Order blocks (last opposite candle before the structure break):")
    L += [f"• {o['side'].upper()} OB {fmt_p(o['bottom'])} - {fmt_p(o['top'])} ({o['status']}, formed by a {o['event']}, "
          f"{(o['mid'] - price) / price * 100:+.2f}% away)" for o in live] or ["• none unmitigated nearby"]
    open_f = sorted([f for f in fvgs if f["status"] != "filled"], key=lambda f: abs(price - f["mid"]))[:3]
    L.append("Fair value gaps (imbalances price tends to revisit):")
    L += [f"• {f['side'].upper()} FVG {fmt_p(f['bottom'])} - {fmt_p(f['top'])} ({f['status']}, {f['size_atr']:.1f} ATR, "
          f"{(f['mid'] - price) / price * 100:+.2f}% away)" for f in open_f] or ["• none open nearby"]
    for side in ("LONG", "SHORT"):
        c = conf[side]
        L.append(f"Confluence {side}: {c['score']}/6 ({c['grade']})" + (" - " + ", ".join(c["notes"]) if c["notes"] else ""))
    return L


# ============================================================
# 4. ORDER FLOW
# ============================================================

def delta_series(d, taker_buy=None):
    """Per-candle volume delta. REAL when taker-buy volume is supplied, otherwise ESTIMATED from where the
    candle closed inside its range (close-location value)."""
    d = prep(d)
    if taker_buy is not None and len(taker_buy) == len(d):
        tb = pd.to_numeric(pd.Series(taker_buy), errors="coerce").fillna(0.0).values
        return pd.Series(2 * tb - d["volume"].values), True
    rng = (d["high"] - d["low"]).replace(0, np.nan)
    clv = ((d["close"] - d["low"]) - (d["high"] - d["close"])) / rng
    return (clv.fillna(0.0) * d["volume"]), False


def cvd_analysis(d, taker_buy=None, window=30):
    d = prep(d)
    delta, real = delta_series(d, taker_buy)
    cvd = delta.cumsum()
    n = len(d)
    out = {"real": real, "cvd_last": float(cvd.iloc[-1]), "delta_last10": float(delta.iloc[-10:].sum()),
           "delta_ratio10": float(delta.iloc[-10:].sum() / max(d["volume"].iloc[-10:].sum(), 1e-12)),
           "divergence": None, "series": cvd}
    if n >= window + 5:
        recent, prior = slice(n - 10, n), slice(n - window, n - 10)
        p_recent, p_prior = d["close"].iloc[recent], d["close"].iloc[prior]
        c_recent, c_prior = cvd.iloc[recent], cvd.iloc[prior]
        if p_recent.max() > p_prior.max() and c_recent.max() < c_prior.max():
            out["divergence"] = "bearish"            # price makes a higher high, buying pressure does not
        elif p_recent.min() < p_prior.min() and c_recent.min() > c_prior.min():
            out["divergence"] = "bullish"            # price makes a lower low, selling pressure does not
    return out


def volume_profile(d, bins=40, lookback=200, value_area=0.70):
    """Volume by price (each candle's volume is spread over its high-low range)."""
    d = prep(d).iloc[-lookback:].reset_index(drop=True)
    if len(d) < 10:
        return None
    lo, hi = float(d["low"].min()), float(d["high"].max())
    if hi <= lo:
        return None
    edges = np.linspace(lo, hi, bins + 1)
    prof = np.zeros(bins)
    for row in d.itertuples():
        a = np.searchsorted(edges, row.low, side="right") - 1
        b = np.searchsorted(edges, row.high, side="left") - 1
        a, b = max(a, 0), min(max(b, a), bins - 1)
        prof[a:b + 1] += row.volume / (b - a + 1)
    total = prof.sum()
    poc_i = int(prof.argmax())
    centers = (edges[:-1] + edges[1:]) / 2
    inc, covered, lo_i, hi_i = {poc_i}, prof[poc_i], poc_i, poc_i
    while covered < value_area * total and (lo_i > 0 or hi_i < bins - 1):
        down = prof[lo_i - 1] if lo_i > 0 else -1
        up = prof[hi_i + 1] if hi_i < bins - 1 else -1
        if up >= down:
            hi_i += 1
            covered += prof[hi_i]
        else:
            lo_i -= 1
            covered += prof[lo_i]
    mean = prof.mean()
    hvn = [float(centers[i]) for i in range(1, bins - 1) if prof[i] > 1.3 * mean and prof[i] >= prof[i - 1] and prof[i] >= prof[i + 1]]
    lvn = [float(centers[i]) for i in range(1, bins - 1) if prof[i] < 0.5 * mean and prof[i] <= prof[i - 1] and prof[i] <= prof[i + 1]]
    price = float(d["close"].iloc[-1])
    vah, val = float(edges[hi_i + 1]), float(edges[lo_i])
    where = ("ABOVE value (bullish acceptance if it holds)" if price > vah else
             "BELOW value (bearish acceptance if it holds)" if price < val else "INSIDE value area (fair price / rotational)")
    return {"poc": float(centers[poc_i]), "vah": vah, "val": val, "hvn": hvn, "lvn": lvn, "where": where,
            "price": price, "poc_dist_pct": (float(centers[poc_i]) - price) / price * 100, "profile": prof, "centers": centers}


def absorption_exhaustion(d, taker_buy=None, scan=12):
    """Effort vs result. ABSORPTION = big volume, tiny range (a passive side soaked up the aggression).
    EXHAUSTION = climactic volume + rejection wick at the end of an extended run."""
    d = prep(d)
    n = len(d)
    if n < 40:
        return []
    atr = last_atr(d)
    delta, real = delta_series(d, taker_buy)
    out = []
    for i in range(n - scan, n):
        row = d.iloc[i]
        rng = float(row["high"] - row["low"])
        if rng <= 0:
            continue
        vr = vol_ratio(d, i)
        loc = (row["close"] - row["low"]) / rng                  # 0 = closed on the low, 1 = on the high
        if vr >= 1.8 and rng <= 0.7 * atr:
            if loc >= 0.6 or (real and delta.iloc[i] < 0 and row["close"] >= row["open"]):
                out.append({"type": "ABSORPTION", "side": "bullish", "i": i, "bars_ago": n - 1 - i, "vol_ratio": vr,
                            "note": "heavy volume but price would not fall - passive buyers absorbed the selling"})
            elif loc <= 0.4 or (real and delta.iloc[i] > 0 and row["close"] <= row["open"]):
                out.append({"type": "ABSORPTION", "side": "bearish", "i": i, "bars_ago": n - 1 - i, "vol_ratio": vr,
                            "note": "heavy volume but price would not rise - passive sellers absorbed the buying"})
        run = float(d["close"].iloc[i - 1] - d["close"].iloc[max(0, i - 9)])
        upper_wick = float(row["high"] - max(row["open"], row["close"])) / rng
        lower_wick = float(min(row["open"], row["close"]) - row["low"]) / rng
        if vr >= 2.2 and run >= 2.5 * atr and upper_wick >= 0.5:
            out.append({"type": "EXHAUSTION", "side": "bearish", "i": i, "bars_ago": n - 1 - i, "vol_ratio": vr,
                        "note": "volume climax + long upper wick after a big run - buyers ran out of fuel"})
        elif vr >= 2.2 and run <= -2.5 * atr and lower_wick >= 0.5:
            out.append({"type": "EXHAUSTION", "side": "bullish", "i": i, "bars_ago": n - 1 - i, "vol_ratio": vr,
                        "note": "volume climax + long lower wick after a big drop - sellers ran out of fuel"})
    return out


def book_metrics(bids, asks, band_pct=0.5):
    """bids/asks = [[price, size_in_base], ...] best first. Returns spread, depth, imbalance, walls."""
    if not bids or not asks:
        return None
    bb, ba = float(bids[0][0]), float(asks[0][0])
    mid = (bb + ba) / 2
    lo, hi = mid * (1 - band_pct / 100), mid * (1 + band_pct / 100)
    bid_d = sum(float(p) * float(s) for p, s in bids if float(p) >= lo)
    ask_d = sum(float(p) * float(s) for p, s in asks if float(p) <= hi)
    tot = bid_d + ask_d
    walls = lambda lv: sorted(([float(p), float(s), float(p) * float(s)] for p, s in lv), key=lambda x: -x[2])[:3]
    return {"best_bid": bb, "best_ask": ba, "mid": mid, "spread": ba - bb, "spread_bps": (ba - bb) / mid * 1e4,
            "bid_depth": bid_d, "ask_depth": ask_d, "imbalance": (bid_d - ask_d) / tot if tot else 0.0,
            "bid_walls": [dict(price=w[0], size=w[1], usd=w[2], dist_pct=(w[0] - mid) / mid * 100) for w in walls(bids)],
            "ask_walls": [dict(price=w[0], size=w[1], usd=w[2], dist_pct=(w[0] - mid) / mid * 100) for w in walls(asks)],
            "band_pct": band_pct}


def market_order_fill(levels, notional_usd, side, mid):
    """Walk the book: average fill price and slippage of a MARKET order of `notional_usd`."""
    left, cost, qty = float(notional_usd), 0.0, 0.0
    for p, s in levels:
        p, s = float(p), float(s)
        take_usd = min(left, p * s)
        qty += take_usd / p
        cost += take_usd
        left -= take_usd
        if left <= 1e-9:
            break
    if qty <= 0:
        return None
    avg = cost / qty
    slip = ((avg - mid) / mid if side == "buy" else (mid - avg) / mid) * 1e4
    return {"avg_price": avg, "slippage_bps": slip, "filled_usd": cost, "unfilled_usd": max(left, 0.0)}


def order_cost(notional, taker_fee, maker_fee, slippage_bps):
    """Market order = taker fee + slippage. Limit order at the touch = maker fee, but it may not fill."""
    market = notional * (taker_fee + slippage_bps / 1e4)
    limit = notional * maker_fee
    return {"market_cost": market, "limit_cost": limit, "saving": market - limit}


def flow_lines(cvd, vp, ae, book, fills, price):
    L = []
    tag = "real taker data" if cvd["real"] else "ESTIMATED from candle close position"
    L.append(f"CVD ({tag}): last 10 candles delta {cvd['delta_ratio10'] * 100:+.0f}% of volume "
             f"({'buyers in control' if cvd['delta_ratio10'] > 0.1 else 'sellers in control' if cvd['delta_ratio10'] < -0.1 else 'balanced'})")
    if cvd["divergence"] == "bearish":
        L.append("⚠️ Bearish CVD divergence: price made a higher high but buying pressure did not confirm.")
    elif cvd["divergence"] == "bullish":
        L.append("⚠️ Bullish CVD divergence: price made a lower low but selling pressure did not confirm.")
    if vp:
        L.append(f"Volume profile: POC {fmt_p(vp['poc'])} ({vp['poc_dist_pct']:+.2f}% from price) | value area "
                 f"{fmt_p(vp['val'])} - {fmt_p(vp['vah'])}")
        L.append(f"Price is {vp['where']}")
        if vp["hvn"]:
            L.append("High-volume nodes (magnets/support-resistance): " + ", ".join(fmt_p(x) for x in vp["hvn"][:4]))
        if vp["lvn"]:
            L.append("Low-volume nodes (price moves fast through these): " + ", ".join(fmt_p(x) for x in vp["lvn"][:4]))
    if ae:
        L.append("Absorption / exhaustion in the last candles:")
        for e in sorted(ae, key=lambda x: x["bars_ago"])[:3]:
            L.append(f"• {e['type']} ({e['side']}) {e['bars_ago']} candles ago, volume {e['vol_ratio']:.1f}x - {e['note']}")
    else:
        L.append("No absorption / exhaustion signature in the last candles.")
    if book:
        L.append(f"Order book: bid {fmt_p(book['best_bid'])} / ask {fmt_p(book['best_ask'])} | spread {book['spread_bps']:.1f} bps")
        L.append(f"Depth within ±{book['band_pct']}%: bids ${book['bid_depth']:,.0f} vs asks ${book['ask_depth']:,.0f} → "
                 f"imbalance {book['imbalance'] * 100:+.0f}% ({'bid-heavy' if book['imbalance'] > 0.15 else 'ask-heavy' if book['imbalance'] < -0.15 else 'balanced'})")
        if book["bid_walls"]:
            w = book["bid_walls"][0]
            L.append(f"Biggest bid wall {fmt_p(w['price'])} (${w['usd']:,.0f}, {w['dist_pct']:+.2f}%)")
        if book["ask_walls"]:
            w = book["ask_walls"][0]
            L.append(f"Biggest ask wall {fmt_p(w['price'])} (${w['usd']:,.0f}, {w['dist_pct']:+.2f}%)")
    for label, f in fills:
        if f:
            L.append(f"Market {label}: avg fill {fmt_p(f['avg_price'])}, slippage {f['slippage_bps']:.1f} bps"
                     + (f" ⚠️ ${f['unfilled_usd']:,.0f} would NOT fill in the visible book" if f["unfilled_usd"] > 1 else ""))
    return L


# ============================================================
# 5. PERPETUAL FUTURES
# ============================================================

def oi_price_read(price_chg, oi_chg, p_thr=0.3, oi_thr=0.5):
    """The four price/open-interest combinations."""
    if price_chg is None or oi_chg is None:
        return {"state": "unknown", "bias": 0, "text": "Not enough price / open-interest data."}
    up, dn = price_chg > p_thr, price_chg < -p_thr
    oi_up, oi_dn = oi_chg > oi_thr, oi_chg < -oi_thr
    if up and oi_up:
        return {"state": "new longs", "bias": 1, "text": "Price UP + OI UP: new money is opening longs - a healthy, strengthening trend (watch funding for crowding)."}
    if up and oi_dn:
        return {"state": "short covering", "bias": 0, "text": "Price UP + OI DOWN: shorts are closing (short squeeze) - a weaker rally that can fade when covering ends."}
    if dn and oi_up:
        return {"state": "new shorts", "bias": -1, "text": "Price DOWN + OI UP: new money is opening shorts - bearish pressure is building."}
    if dn and oi_dn:
        return {"state": "long liquidation", "bias": 0, "text": "Price DOWN + OI DOWN: longs are closing / being liquidated (capitulation) - selling pressure fades as positions clear."}
    return {"state": "flat", "bias": 0, "text": "Price and OI barely moved - no new positioning, wait for a catalyst."}


def funding_read(rate):
    """rate = funding per 8h as a fraction (0.0001 = 0.01%)."""
    if rate is None:
        return {"state": "unknown", "bias": 0, "text": "Funding rate unavailable.", "annual_pct": None}
    ann = rate * 3 * 365 * 100
    if rate >= 0.0008:
        s, b, t = "extreme positive", -1, "Longs are paying a lot: very crowded longs, high long-squeeze / pullback risk."
    elif rate >= 0.0003:
        s, b, t = "high positive", -1, "Longs are paying noticeably more than normal: getting crowded."
    elif rate > 0.00005:
        s, b, t = "normal positive", 0, "Slightly positive: the normal state of a healthy uptrend (baseline is 0.01% per 8h)."
    elif rate >= -0.00005:
        s, b, t = "neutral", 0, "Around zero: balanced positioning."
    elif rate > -0.0003:
        s, b, t = "negative", 1, "Shorts are paying: bearish crowd, bounces can squeeze them."
    else:
        s, b, t = "extreme negative", 1, "Shorts are paying a lot: very crowded shorts, high short-squeeze risk."
    return {"state": s, "bias": b, "text": t, "annual_pct": ann}


def funding_cost(notional, rate_8h, hours=24, side="long"):
    """Funding is paid every 8h. Positive rate: longs pay shorts. Returns USD (negative = you RECEIVE)."""
    payments = hours / 8.0
    amount = notional * rate_8h * payments
    return amount if side == "long" else -amount


def ls_read(ratio):
    if ratio is None:
        return {"state": "unknown", "bias": 0, "text": "Long/short ratio unavailable."}
    if ratio >= 2.0:
        return {"state": "crowded long", "bias": -1, "text": f"Long/short account ratio {ratio:.2f}: far more accounts are long - crowded; contrarian risk of a flush down."}
    if ratio <= 0.7:
        return {"state": "crowded short", "bias": 1, "text": f"Long/short account ratio {ratio:.2f}: far more accounts are short - crowded; contrarian risk of a squeeze up."}
    return {"state": "balanced", "bias": 0, "text": f"Long/short account ratio {ratio:.2f}: reasonably balanced."}


def liquidation_cascade(prices, oi, liq_long=None, liq_short=None, price_thr=1.5, oi_thr=2.0):
    """prices / oi = chronological lists over the same window. A cascade = sharp move AND open interest
    collapsing at the same time (positions forced out, not just traders choosing to leave)."""
    if len(prices) < 3 or len(oi) < 3 or not prices[0] or not oi[0]:
        return None
    pc = (prices[-1] - prices[0]) / prices[0] * 100
    oc = (oi[-1] - oi[0]) / oi[0] * 100
    ext_low = (min(prices) - prices[0]) / prices[0] * 100
    ext_high = (max(prices) - prices[0]) / prices[0] * 100
    if (pc <= -price_thr or ext_low <= -price_thr * 1.3) and oc <= -oi_thr:
        return {"kind": "LONG cascade", "price_chg": pc, "oi_chg": oc,
                "text": f"Long liquidation cascade: price {pc:+.1f}% while open interest dropped {oc:.1f}% - forced selling. "
                        "These flushes often mark short-term bottoms once the OI reset is done, but do not catch the first candle."}
    if (pc >= price_thr or ext_high >= price_thr * 1.3) and oc <= -oi_thr:
        return {"kind": "SHORT squeeze", "price_chg": pc, "oi_chg": oc,
                "text": f"Short squeeze: price {pc:+.1f}% while open interest dropped {oc:.1f}% - shorts forced to buy back. "
                        "Squeezes fade quickly once the covering ends."}
    big = (liq_long or 0) + (liq_short or 0)
    if big > 0:
        side = "longs" if (liq_long or 0) >= (liq_short or 0) else "shorts"
        return {"kind": "liquidations (no cascade)", "price_chg": pc, "oi_chg": oc,
                "text": f"Recent liquidations are mostly {side} (${big:,.0f}); no cascade pattern in price + OI."}
    return None


def combine_derivs(price_chg, oi_chg, funding, ls, cascade=None):
    """Combine price + OI + funding + positioning into one plain verdict."""
    oi_r, f_r, ls_r = oi_price_read(price_chg, oi_chg), funding_read(funding), ls_read(ls)
    crowd = f_r["bias"] + ls_r["bias"]               # -2 = crowded longs, +2 = crowded shorts
    score = oi_r["bias"] + crowd
    flags = []
    if oi_r["state"] == "new longs" and f_r["bias"] < 0:
        flags.append("rising longs + expensive funding = crowded trade, squeeze risk - do not chase")
    if oi_r["state"] == "new shorts" and f_r["bias"] > 0:
        flags.append("rising shorts + negative funding = crowded shorts, bounce risk - do not chase shorts")
    if oi_r["state"] == "short covering":
        flags.append("rally is driven by covering, not new buyers - treat it as weaker")
    if oi_r["state"] == "long liquidation":
        flags.append("OI flushed out - once it stabilises, selling pressure is mostly done")
    if cascade:
        flags.append(cascade["text"])
    if crowd <= -2:
        verdict = "⚠️ CROWDED LONG - the market is lopsided; a flush is more likely than a clean breakout."
    elif crowd >= 2:
        verdict = "⚠️ CROWDED SHORT - the market is lopsided; a squeeze is more likely than a clean breakdown."
    elif oi_r["state"] == "new longs" and f_r["bias"] == 0 and ls_r["bias"] >= 0:
        verdict = "🟢 Healthy bullish positioning (new longs, funding not stretched)."
    elif oi_r["state"] == "new shorts" and f_r["bias"] == 0 and ls_r["bias"] <= 0:
        verdict = "🔴 Bearish positioning building (new shorts, funding not stretched)."
    elif oi_r["state"] == "new longs" and f_r["bias"] < 0:
        verdict = "🟠 Bullish but getting crowded (new longs + expensive funding) - do not chase; pullbacks are likelier."
    elif oi_r["state"] == "new shorts" and f_r["bias"] > 0:
        verdict = "🟠 Bearish but getting crowded (new shorts + negative funding) - do not chase; bounces are likelier."
    else:
        verdict = "⚪ Mixed positioning - no clear edge from derivatives alone."
    return {"verdict": verdict, "flags": flags, "oi": oi_r, "funding": f_r, "ls": ls_r, "score": score}


def perp_lines(price_chg, oi_chg, funding, ls, cascade, combo, oi_usd=None, window_label="24h"):
    L = []
    L.append(f"Price {window_label}: {price_chg:+.2f}% | Open interest {window_label}: "
             f"{('n/a' if oi_chg is None else f'{oi_chg:+.2f}%')}" + (f" (OI ≈ ${oi_usd / 1e9:.2f}B)" if oi_usd and oi_usd > 1e8 else ""))
    L.append("• " + combo["oi"]["text"])
    f = combo["funding"]
    if funding is not None:
        L.append(f"• Funding {funding * 100:+.4f}% per 8h (≈ {f['annual_pct']:+.0f}% a year): {f['text']}")
        cost = funding_cost(10000, funding, 24, "long")
        L.append(f"  Holding a $10,000 long {'costs you' if cost > 0 else 'pays you'} about ${abs(cost):.2f} per day "
                 f"(a short does the opposite).")
    else:
        L.append("• " + f["text"])
    L.append("• " + combo["ls"]["text"])
    L += [f"• {x}" for x in combo["flags"][:3]]
    L.append(combo["verdict"])
    return L


# ============================================================
# 6. CONTEXT: ATR, REGIME, FIBONACCI, VWAP, MULTI-TIMEFRAME
# ============================================================

def adx_series(d, n=14):
    up, dn = d["high"].diff(), -d["low"].diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=d.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=d.index)
    atr = atr_series(d, n).replace(0, np.nan)
    pdi = (100 * plus.ewm(alpha=1 / n, adjust=False).mean() / atr).fillna(0.0)
    mdi = (100 * minus.ewm(alpha=1 / n, adjust=False).mean() / atr).fillna(0.0)
    dx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).fillna(0.0)    # no movement = no trend
    return dx.ewm(alpha=1 / n, adjust=False).mean()


def atr_stats(d, lookback=120):
    d = prep(d)
    a = atr_series(d)
    price = float(d["close"].iloc[-1])
    cur = float(a.iloc[-1])
    hist = a.iloc[-lookback:]
    pctl = float((hist <= cur).mean() * 100)
    label = "very high" if pctl >= 85 else "high" if pctl >= 65 else "normal" if pctl >= 30 else "low"
    return {"atr": cur, "atr_pct": cur / price * 100, "percentile": pctl, "label": label,
            "stops": {m: (price - m * cur, price + m * cur) for m in (1.0, 1.5, 2.0)}}


def market_regime(d, st=None):
    d = prep(d)
    st = st or structure_state(d)
    adx = float(adx_series(d).iloc[-1])
    at = atr_stats(d)
    w = ((d["close"].rolling(20).std() * 4) / d["close"].rolling(20).mean() * 100).dropna()
    bbp = float((w.iloc[-100:] < w.iloc[-1]).mean() * 100) if len(w) else 50.0
    ema50 = float(d["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    price = float(d["close"].iloc[-1])
    if bbp <= 15 and adx < 22:
        name, play = "SQUEEZE (compression)", "Volatility is coiled. Wait for a close outside the range with volume; do not fade the first break blindly."
    elif adx >= 25 and st["trend"] == "UP" and price > ema50:
        name, play = "TRENDING UP", "Trend-following works: buy pullbacks into discount / order blocks, trail stops under swing lows."
    elif adx >= 25 and st["trend"] == "DOWN" and price < ema50:
        name, play = "TRENDING DOWN", "Trend-following works: sell rallies into premium / order blocks, trail stops over swing highs."
    elif at["percentile"] >= 85:
        name, play = "VOLATILE EXPANSION", "Moves are large and fast: cut size, widen stops, avoid chasing candles."
    elif adx < 20:
        name, play = "RANGE", "Mean reversion works: fade the edges of the range, take profit near the middle, stop outside the range."
    else:
        name, play = "TRANSITION", "Direction is not established: smaller size, wait for a clear structure break."
    return {"name": name, "playbook": play, "adx": adx, "atr_pctile": at["percentile"], "bb_width_pctile": bbp}


def fib_levels(hi, lo, leg="up"):
    """Retracements of a leg and extension targets beyond it."""
    rng = hi - lo
    retr = {r: (hi - r * rng if leg == "up" else lo + r * rng) for r in (0.236, 0.382, 0.5, 0.618, 0.705, 0.786)}
    ext = {e: (lo + e * rng if leg == "up" else hi - e * rng) for e in (1.272, 1.618, 2.0, 2.618)}
    return {"retracements": retr, "extensions": ext, "leg": leg, "high": hi, "low": lo}


def anchored_vwap(d, anchor_i):
    """VWAP and ±1σ bands starting at candle `anchor_i`."""
    d = prep(d)
    seg = d.iloc[anchor_i:]
    if len(seg) < 2 or seg["volume"].sum() <= 0:
        return None
    tp = (seg["high"] + seg["low"] + seg["close"]) / 3
    cv = seg["volume"].cumsum()
    vw = (tp * seg["volume"]).cumsum() / cv
    var = ((tp - vw) ** 2 * seg["volume"]).cumsum() / cv
    v, sd, price = float(vw.iloc[-1]), float(np.sqrt(var.iloc[-1])), float(d["close"].iloc[-1])
    return {"vwap": v, "upper": v + sd, "lower": v - sd, "anchor_i": anchor_i, "price_vs": "above" if price > v else "below",
            "dist_pct": (price - v) / v * 100}


def vwap_set(d, st):
    """Anchored VWAPs from the last major swing low, swing high and the start of the current UTC day."""
    d = prep(d)
    out = {}
    if st["last_low"]:
        out["swing low"] = anchored_vwap(d, st["last_low"]["i"])
    if st["last_high"]:
        out["swing high"] = anchored_vwap(d, st["last_high"]["i"])
    day = (d["time"] // 86_400_000).astype(int)
    start = int(day[day == day.iloc[-1]].index[0])
    out["today (UTC)"] = anchored_vwap(d, min(start, len(d) - 3))
    return {k: v for k, v in out.items() if v}


TF_WEIGHT = {"5m": 0.5, "15m": 1.0, "30m": 1.0, "1h": 1.5, "4h": 2.0, "1d": 3.0, "1w": 3.0}


def mtf_alignment(dfs):
    """dfs = {'15m': df, '1h': df, '4h': df, '1d': df}. Top-down read: higher timeframes set the bias."""
    rows, score, wsum = [], 0.0, 0.0
    for tf, df in dfs.items():
        d = prep(df)
        if len(d) < 30:
            continue
        st = structure_state(d)
        pdi = premium_discount(d, st)
        reg = market_regime(d, st)
        v = {"UP": 1, "DOWN": -1}.get(st["trend"], 0)
        w = TF_WEIGHT.get(tf, 1.0)
        score += v * w
        wsum += w
        last_ev = st["events"][-1] if st["events"] else None
        rows.append({"tf": tf, "trend": st["trend"], "zone": pdi["zone"] if pdi else None,
                     "pos": pdi["pos"] if pdi else None, "regime": reg["name"],
                     "last_event": f"{last_ev['type']} {last_ev['dir']}" if last_ev else "none", "w": w})
    norm = score / wsum if wsum else 0.0
    order = sorted(rows, key=lambda r: -r["w"])
    htf = next((r for r in order if r["trend"] in ("UP", "DOWN")), None)
    ltf = sorted(rows, key=lambda r: r["w"])[0] if rows else None
    narrative = "Not enough data."
    if htf and ltf:
        if ltf["trend"] == htf["trend"]:
            narrative = (f"ALIGNED: {htf['tf']} and {ltf['tf']} both {htf['trend']} - trade with the trend, "
                         f"enter on pullbacks.")
        elif ltf["trend"] in ("UP", "DOWN"):
            narrative = (f"COUNTER-TREND: {htf['tf']} is {htf['trend']} but {ltf['tf']} is {ltf['trend']} - "
                         f"the lower timeframe move is a pullback/correction unless {htf['tf']} structure breaks.")
        else:
            narrative = f"{htf['tf']} is {htf['trend']}; {ltf['tf']} has no clear structure - wait for a trigger."
    return {"rows": rows, "score": norm, "narrative": narrative,
            "label": "BULLISH" if norm >= 0.4 else "BEARISH" if norm <= -0.4 else "MIXED"}


def mtf_lines(m):
    L = [f"Overall (higher timeframes weigh more): {m['label']} ({m['score']:+.2f})"]
    for r in sorted(m["rows"], key=lambda r: -r["w"]):
        icon = {"UP": "🟢", "DOWN": "🔴"}.get(r["trend"], "⚪")
        zone = f"{r['zone'].title()} {r['pos'] * 100:.0f}%" if r["zone"] else "n/a"
        L.append(f"{r['tf']:>3} {icon} {r['trend']:<5} | {zone:<14} | {r['regime']} | last: {r['last_event']}")
    L.append(m["narrative"])
    return L


# ============================================================
# 7. RISK MATHS
# ============================================================

def position_size(account, risk_pct, entry, stop, fee_rate=0.0005, leverage=None):
    """Size so that hitting the stop loses exactly `risk_pct` of the account (fees included)."""
    stop_pct = abs(entry - stop) / entry
    if stop_pct <= 0 or account <= 0:
        return None
    risk_usd = account * risk_pct / 100
    notional = risk_usd / (stop_pct + 2 * fee_rate)
    min_lev = notional / account
    out = {"risk_usd": risk_usd, "risk_pct": risk_pct, "stop_pct": stop_pct * 100, "notional": notional, "qty": notional / entry,
           "fees_usd": notional * 2 * fee_rate, "min_leverage": min_lev, "side": "long" if stop < entry else "short"}
    if leverage:
        out["margin"] = notional / leverage
        out["margin_pct_of_account"] = notional / leverage / account * 100
    return out


def rr_ratio(entry, stop, target, fee_rate=0.0005):
    risk, reward = abs(entry - stop), abs(target - entry)
    if risk <= 0:
        return None
    rr = reward / risk
    fee_r = 2 * fee_rate * entry / risk
    be = (1 + fee_r) / (rr + 1)
    return {"rr": rr, "risk_pct": risk / entry * 100, "reward_pct": reward / entry * 100,
            "breakeven_winrate": be * 100, "fee_in_r": fee_r}


def expectancy(win_rate, avg_win_r, avg_loss_r=1.0):
    """win_rate as 0-1. Expectancy in R per trade."""
    e = win_rate * avg_win_r - (1 - win_rate) * abs(avg_loss_r)
    return {"expectancy_r": e, "profit_factor": (win_rate * avg_win_r) / ((1 - win_rate) * abs(avg_loss_r))
            if win_rate < 1 and avg_loss_r else float("inf")}


def trade_stats(rs):
    """Statistics from a list of closed-trade results in R."""
    rs = [float(r) for r in rs if r is not None]
    n = len(rs)
    if not n:
        return None
    wins, losses = [r for r in rs if r > 0], [r for r in rs if r < 0]
    wr = len(wins) / n
    aw = sum(wins) / len(wins) if wins else 0.0
    al = abs(sum(losses) / len(losses)) if losses else 0.0
    exp = sum(rs) / n
    sd = float(np.std(rs, ddof=1)) if n > 1 else 0.0
    streak = cur = 0
    for r in rs:
        cur = cur + 1 if r < 0 else 0
        streak = max(streak, cur)
    gl = abs(sum(losses))
    return {"n": n, "win_rate": wr * 100, "avg_win_r": aw, "avg_loss_r": al, "expectancy_r": exp,
            "profit_factor": (sum(wins) / gl) if gl > 0 else float("inf"), "total_r": sum(rs), "sd": sd,
            "sqn": (exp / sd * math.sqrt(n)) if sd > 0 else 0.0, "longest_loss_streak": streak,
            "reliable": n >= 30}


def max_drawdown(rs, risk_pct=None):
    """Max peak-to-trough in R. With risk_pct also the % of equity (compounded)."""
    peak = eq = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    out = {"max_dd_r": dd}
    if risk_pct:
        e = peak_e = 1.0
        worst = 0.0
        for r in rs:
            e *= 1 + r * risk_pct / 100
            peak_e = max(peak_e, e)
            worst = max(worst, (peak_e - e) / peak_e)
        out["max_dd_pct"] = worst * 100
    return out


def recovery_needed(dd_pct):
    """Gain required to get back to break-even after a drawdown."""
    dd = dd_pct / 100
    return (dd / (1 - dd)) * 100 if dd < 1 else float("inf")


def risk_of_ruin(win_rate, rr, risk_pct, ruin_dd_pct=50.0, trades=200, sims=4000, seed=7):
    """Monte Carlo: probability that equity suffers a drawdown of `ruin_dd_pct` within `trades` trades,
    risking a fixed % of current equity per trade."""
    rng = np.random.default_rng(seed)
    wins = rng.random((sims, trades)) < win_rate
    mult = np.where(wins, 1 + rr * risk_pct / 100, 1 - risk_pct / 100)
    eq = np.cumprod(mult, axis=1)
    peak = np.maximum.accumulate(np.concatenate([np.ones((sims, 1)), eq], axis=1), axis=1)[:, 1:]
    dd = (peak - eq) / peak
    max_dd = dd.max(axis=1)
    ruined = (max_dd >= ruin_dd_pct / 100)
    return {"ruin_prob": float(ruined.mean() * 100), "median_final": float(np.median(eq[:, -1])),
            "dd_p95": float(np.percentile(max_dd, 95) * 100), "dd_median": float(np.median(max_dd) * 100),
            "expectancy_r": win_rate * rr - (1 - win_rate), "trades": trades}


def leverage_liquidation(entry, leverage, side="long", mmr=0.005, fee_rate=0.0005):
    """Approximate ISOLATED-margin liquidation price (exchanges differ slightly)."""
    if leverage < 1:
        return None
    if side == "long":
        liq = entry * (1 - 1 / leverage + mmr + fee_rate)
    else:
        liq = entry * (1 + 1 / leverage - mmr - fee_rate)
    dist = abs(entry - liq) / entry * 100
    return {"liq_price": liq, "liq_dist_pct": dist, "leverage": leverage, "side": side}


def max_safe_leverage(stop_pct, mmr=0.005, fee_rate=0.0005, buffer=2.0):
    """Highest leverage where the liquidation price is at least `buffer` x further away than the stop."""
    need = stop_pct / 100 * buffer + mmr + fee_rate
    return max(1.0, math.floor(1 / need)) if need > 0 else 1.0


def size_lines(res, entry, stop, leverage=None):
    L = [f"Direction: {res['side'].upper()} | entry {fmt_p(entry)} | stop {fmt_p(stop)} ({res['stop_pct']:.2f}% away)",
         f"Risk if stopped: ${res['risk_usd']:,.2f} (fees included ${res['fees_usd']:,.2f})",
         f"Position: {res['qty']:.6g} units ≈ ${res['notional']:,.2f} notional",
         f"Minimum leverage needed to open it: {res['min_leverage']:.2f}x"]
    if leverage:
        margin = res["notional"] / leverage
        acct = res["risk_usd"] / (res["risk_pct"] / 100) if res.get("risk_pct") else None
        L.append(f"At {leverage:g}x: margin ${margin:,.2f}" + (f" ({margin / acct * 100:.1f}% of account)" if acct else ""))
        liq = leverage_liquidation(entry, leverage, res["side"])
        if liq:
            safe = liq["liq_dist_pct"] > res["stop_pct"] * 2
            L.append(f"Approx. liquidation {fmt_p(liq['liq_price'])} ({liq['liq_dist_pct']:.1f}% away) - "
                     + ("stop is well inside it ✅" if safe else "⚠️ too close to your stop - lower the leverage"))
    L.append(f"Highest sensible leverage for this stop: {max_safe_leverage(res['stop_pct']):g}x")
    return L


# ============================================================
# 8. REPORTS  (plain text, shared by both bots - the bots only fetch data and send the text)
# ============================================================

def _head(title, coin, tf, price):
    return [f"{title} - {coin} {tf}" if tf else f"{title} - {coin}", "━━━━━━━━━━━━━━━━━━━━",
            f"Price {fmt_p(price)}", ""]


def report_structure(coin, tf, df):
    d = prep(df)
    if len(d) < 30:
        return f"Not enough {tf} candles for {coin} (need 30+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    L = _head("📐 MARKET STRUCTURE", coin, tf, price) + structure_lines(st, price)
    L += ["", "How to read: HH/HL = buyers keep winning; LH/LL = sellers keep winning. A BOS means the trend continues; "
              "a CHoCH is the FIRST break against it (an early reversal warning, not a signal by itself)."]
    return "\n".join(L)


def report_liquidity(coin, tf, df):
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    pools = liquidity_pools(d)
    br = classify_breaks(d, pools)
    hunts = stop_hunts(d, br)
    ind = inducement(d, st)
    L = _head("💧 LIQUIDITY MAP", coin, tf, price) + liquidity_lines(price, pools, br, hunts, ind)
    L += ["", "How to read: stops cluster above equal highs and below equal lows - price is often pulled there first. "
              "A wick through + close back inside = SWEEP (grab). A close beyond that HOLDS on volume = genuine breakout."]
    return "\n".join(L)


def report_smc(coin, tf, df):
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    pools = liquidity_pools(d)
    br = classify_breaks(d, pools)
    obs, fvgs, pdi = order_blocks(d, st), fair_value_gaps(d), premium_discount(d, st)
    conf = smc_confluence(price, st, pools, br, obs, fvgs, pdi)
    L = _head("🧱 SMART-MONEY ZONES", coin, tf, price) + smc_lines(price, obs, fvgs, pdi, conf)
    L += ["", "How to read: the best idea combines a liquidity sweep, a structure break, and a retest of an unmitigated "
              "order block / FVG inside the discount (longs) or premium (shorts). More boxes ticked = higher quality."]
    return "\n".join(L)


def report_flow(coin, tf, df, taker_buy=None, book=None, taker_fee=0.001, maker_fee=0.0008, sizes=(1000, 10000, 100000)):
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    price = float(d["close"].iloc[-1])
    tb = taker_buy if (taker_buy is not None and len(taker_buy) == len(d)) else None
    cvd = cvd_analysis(d, tb)
    vp = volume_profile(d)
    ae = absorption_exhaustion(d, tb)
    bm, fills = None, []
    if book and book.get("bids") and book.get("asks"):
        bm = book_metrics(book["bids"], book["asks"])
        for usd in sizes:
            fills.append((f"BUY ${usd:,.0f}", market_order_fill(book["asks"], usd, "buy", bm["mid"])))
        mid_size = sizes[min(1, len(sizes) - 1)]
        f = market_order_fill(book["asks"], mid_size, "buy", bm["mid"])
        L_cost = order_cost(mid_size, taker_fee, maker_fee, f["slippage_bps"] if f else 0.0)
    else:
        L_cost = None
    L = _head("🌊 ORDER FLOW", coin, tf, price) + flow_lines(cvd, vp, ae, bm, fills, price)
    if L_cost:
        L.append(f"Market vs limit on ${sizes[min(1, len(sizes) - 1)]:,.0f}: market order costs about ${L_cost['market_cost']:,.2f} "
                 f"(taker fee + slippage), a limit order at the touch ≈ ${L_cost['limit_cost']:,.2f} (maker fee) - "
                 f"saves ${L_cost['saving']:,.2f} but only if it gets filled.")
    L += ["", "How to read: CVD shows who is aggressive (market orders). Price up + CVD down = weak. Volume profile: the POC is "
              "the 'fair price' magnet; price tends to travel fast through low-volume nodes."]
    return "\n".join(L)


def report_perp(coin, price_hist, oi_hist, funding, ls, liq_long=None, liq_short=None, window_label="24h"):
    """price_hist / oi_hist: chronological lists covering the same window (e.g. last 24 hourly values)."""
    price = price_hist[-1] if price_hist else None
    pc = pct_chg(price_hist[-1], price_hist[0]) if len(price_hist) >= 2 else None
    oc = pct_chg(oi_hist[-1], oi_hist[0]) if len(oi_hist) >= 2 else None
    cascade = liquidation_cascade(price_hist, oi_hist, liq_long, liq_short) if len(price_hist) >= 3 and len(oi_hist) >= 3 else None
    combo = combine_derivs(pc, oc, funding, ls, cascade)
    L = _head("📈 PERPETUAL FUTURES", coin, "", price) if price else [f"📈 PERPETUAL FUTURES - {coin}", "━━━━━━━━━━━━━━━━━━━━", ""]
    L += perp_lines(pc if pc is not None else 0.0, oc, funding, ls, cascade, combo,
                    oi_usd=oi_hist[-1] if oi_hist else None, window_label=window_label)
    L += ["", "How to read: price + open interest tell you whether NEW money is entering. Funding tells you how crowded one side is. "
              "Crowded + a trigger (sharp move) = liquidation cascade."]
    return "\n".join(L)


def report_mtf(coin, dfs, main_tf="1h"):
    dfs = {tf: prep(df) for tf, df in dfs.items() if df is not None and len(df) >= 30}
    if not dfs:
        return f"Not enough candle data for {coin}."
    m = mtf_alignment(dfs)
    main = dfs.get(main_tf) if main_tf in dfs else list(dfs.values())[0]
    main_tf = main_tf if main_tf in dfs else list(dfs.keys())[0]
    st = structure_state(main)
    price = float(main["close"].iloc[-1])
    reg, at = market_regime(main, st), atr_stats(main)
    L = _head("🧭 MULTI-TIMEFRAME + CONTEXT", coin, "", price) + mtf_lines(m)
    L += ["", f"Regime ({main_tf}): {reg['name']} (ADX {reg['adx']:.0f}, ATR percentile {reg['atr_pctile']:.0f}, "
              f"squeeze percentile {reg['bb_width_pctile']:.0f})", f"→ {reg['playbook']}",
          f"Volatility: ATR {fmt_p(at['atr'])} = {at['atr_pct']:.2f}% of price ({at['label']}, {at['percentile']:.0f}th percentile)",
          f"ATR stops: 1× {fmt_p(at['stops'][1.0][0])} | 1.5× {fmt_p(at['stops'][1.5][0])} | 2× {fmt_p(at['stops'][2.0][0])} (longs; mirror for shorts)"]
    pdi = premium_discount(main, st)
    if pdi:
        fb = fib_levels(pdi["high"], pdi["low"], pdi["leg"])
        L += ["", f"Fibonacci of the {pdi['leg']}-leg {fmt_p(pdi['low'])} → {fmt_p(pdi['high'])}:",
              "Retracements: " + " | ".join(f"{k:g}: {fmt_p(v)}" for k, v in fb["retracements"].items() if k in (0.382, 0.5, 0.618, 0.786)),
              "Extensions:   " + " | ".join(f"{k:g}: {fmt_p(v)}" for k, v in fb["extensions"].items() if k in (1.272, 1.618, 2.0))]
    vw = vwap_set(main, st)
    if vw:
        L += ["", "Anchored VWAP (fair price of everyone who bought/sold since the anchor):"]
        for name, v in vw.items():
            L.append(f"• from {name}: {fmt_p(v['vwap'])} (band {fmt_p(v['lower'])} - {fmt_p(v['upper'])}) - price {v['price_vs']} by {abs(v['dist_pct']):.2f}%")
    return "\n".join(L)


def report_pro(coin, tf, df, dfs=None, perp=None, taker_buy=None, book=None):
    """One compact sheet with the headline of every module."""
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    pools = liquidity_pools(d)
    br = classify_breaks(d, pools)
    obs, fvgs, pdi = order_blocks(d, st), fair_value_gaps(d), premium_discount(d, st)
    conf = smc_confluence(price, st, pools, br, obs, fvgs, pdi)
    tb = taker_buy if (taker_buy is not None and len(taker_buy) == len(d)) else None
    cvd, vp, ae = cvd_analysis(d, tb), volume_profile(d), absorption_exhaustion(d, tb)
    reg, at = market_regime(d, st), atr_stats(d)
    L = _head("🧠 PRO DATA SHEET", coin, tf, price)
    ev = st["events"][-1] if st["events"] else None
    L.append(f"📐 Structure: {st['trend']} | " + (f"last: {ev['type']} {ev['dir']} {ev['bars_ago']} candles ago" if ev else "no break yet")
             + (f" | protected {st['protected']['side']} {fmt_p(st['protected']['price'])}" if st["protected"] else ""))
    up = sorted([p for p in pools if not p["swept"] and p["side"] == "BSL" and p["price"] > price], key=lambda p: p["price"])
    dn = sorted([p for p in pools if not p["swept"] and p["side"] == "SSL" and p["price"] < price], key=lambda p: -p["price"])
    L.append("💧 Liquidity: " + (f"BSL {fmt_p(up[0]['price'])} ({up[0]['dist_pct']:+.1f}%)" if up else "no BSL above") + " | "
             + (f"SSL {fmt_p(dn[0]['price'])} ({dn[0]['dist_pct']:+.1f}%)" if dn else "no SSL below")
             + (f" | last: {br[0]['kind']} of {br[0]['side']} {br[0]['bars_ago']} candles ago" if br else ""))
    if pdi:
        L.append(f"🧱 SMC: {pdi['zone']} {pdi['pos'] * 100:.0f}% of range | OTE {fmt_p(pdi['ote_low'])}-{fmt_p(pdi['ote_high'])}"
                 + (" (price inside)" if pdi["in_ote"] else "") + f" | confluence LONG {conf['LONG']['score']}/6, SHORT {conf['SHORT']['score']}/6")
    flow = f"🌊 Flow: delta {cvd['delta_ratio10'] * 100:+.0f}% ({'real' if cvd['real'] else 'est.'})"
    if vp:
        flow += f" | POC {fmt_p(vp['poc'])} ({vp['where'].split(' (')[0].lower()})"
    if cvd["divergence"]:
        flow += f" | {cvd['divergence']} CVD divergence"
    if ae:
        e = sorted(ae, key=lambda x: x["bars_ago"])[0]
        flow += f" | {e['type'].lower()} ({e['side']}) {e['bars_ago']} candles ago"
    L.append(flow)
    if perp:
        L.append("📈 Perps: " + perp)
    if dfs:
        m = mtf_alignment({k: v for k, v in dfs.items() if v is not None and len(v) >= 30})
        L.append(f"🧭 MTF: {m['label']} - {m['narrative']}")
    L.append(f"🌡 Regime: {reg['name']} | ATR {at['atr_pct']:.2f}% ({at['label']})")
    bias = ("LONG" if conf["LONG"]["score"] > conf["SHORT"]["score"] + 1 else
            "SHORT" if conf["SHORT"]["score"] > conf["LONG"]["score"] + 1 else "NEUTRAL")
    L += ["", f"Bottom line: smart-money lean = {bias} (LONG {conf['LONG']['score']} vs SHORT {conf['SHORT']['score']}). "
              "Use /structure /liquidity /smc /flow /perp /mtf for the detail. Analysis only - not advice."]
    return "\n".join(L)


# ---------------- risk calculators: argument parsing + reports ----------------

def num(text, default=None):
    """'1.5%' '$500' '5x' '65,000' -> float."""
    if text is None:
        return default
    t = str(text).strip().lower().replace(",", "").replace("$", "").replace("%", "").replace("x", "").replace("r", "")
    try:
        return float(t)
    except ValueError:
        return default


def risk_command(cmd, args, account=1000.0, risk_pct=1.0, fee_rate=0.0005, history_r=None):
    """Handles /size /rr /expectancy /drawdown /ruin /leverage. Returns the reply text."""
    a = [x for x in args if x]
    history_r = history_r or []
    if cmd == "size":
        if len(a) < 2:
            return ("Position size so that a stop-out loses exactly your chosen risk.\n"
                    "Usage: /size ENTRY STOP [RISK%] [LEVERAGE]\n"
                    f"Example: /size 65000 63500 1 5x   (account used: ${account:,.0f}, default risk {risk_pct:g}%)")
        entry, stop = num(a[0]), num(a[1])
        rp, lev = num(a[2], risk_pct) if len(a) > 2 else risk_pct, num(a[3]) if len(a) > 3 else None
        if not entry or not stop or entry <= 0 or stop <= 0:
            return "Entry and stop must be positive prices. Example: /size 65000 63500"
        res = position_size(account, rp, entry, stop, fee_rate, lev)
        if not res:
            return "Entry and stop cannot be equal."
        return "\n".join(["📐 POSITION SIZE", "━━━━━━━━━━━━━━━━━━━━", f"Account ${account:,.0f} | risk {rp:g}% per trade"]
                         + size_lines(res, entry, stop, lev)
                         + ["", "Rule: the stop decides the size - never the other way round."])
    if cmd == "rr":
        if len(a) < 3:
            return "Usage: /rr ENTRY STOP TARGET\nExample: /rr 65000 63500 69000"
        e, s_, t = num(a[0]), num(a[1]), num(a[2])
        if not all([e, s_, t]):
            return "Entry, stop and target must be numbers. Example: /rr 65000 63500 69000"
        r = rr_ratio(e, s_, t, fee_rate)
        if not r:
            return "Entry and stop cannot be equal."
        verdict = "✅ attractive" if r["rr"] >= 2 else "🟡 acceptable only with a high win rate" if r["rr"] >= 1.2 else "❌ poor - skip or move the target"
        return "\n".join(["⚖️ RISK : REWARD", "━━━━━━━━━━━━━━━━━━━━",
                          f"Risk {r['risk_pct']:.2f}% | reward {r['reward_pct']:.2f}% → R:R = 1 : {r['rr']:.2f}  ({verdict})",
                          f"Break-even win rate (fees included): {r['breakeven_winrate']:.1f}% - you must win MORE often than this.",
                          f"Fees cost about {r['fee_in_r']:.2f}R per round trip on this stop."])
    if cmd == "expectancy":
        if len(a) >= 2:
            wr, aw = num(a[0]) / 100, num(a[1])
            al = num(a[2], 1.0) if len(a) > 2 else 1.0
            e = expectancy(wr, aw, al)
            src = f"win rate {wr * 100:g}%, average win {aw:g}R, average loss {al:g}R"
            ts = None
        else:
            ts = trade_stats(history_r)
            if not ts:
                return ("No closed trades yet. Usage: /expectancy WIN% AVG_WIN_R [AVG_LOSS_R]\n"
                        "Example: /expectancy 45 2   (45% winners, winners pay 2R, losers cost 1R)")
            e = {"expectancy_r": ts["expectancy_r"], "profit_factor": ts["profit_factor"]}
            src = f"your {ts['n']} closed trades"
        L = ["🎲 EXPECTANCY", "━━━━━━━━━━━━━━━━━━━━", f"Based on {src}",
             f"Expectancy: {e['expectancy_r']:+.2f}R per trade | profit factor {e['profit_factor']:.2f}"]
        if ts:
            L += [f"Win rate {ts['win_rate']:.0f}% | avg win {ts['avg_win_r']:.2f}R | avg loss {ts['avg_loss_r']:.2f}R | "
                  f"total {ts['total_r']:+.1f}R | longest losing streak {ts['longest_loss_streak']}"]
            if not ts["reliable"]:
                L.append(f"⚠️ Only {ts['n']} trades - treat this as a rough guide (30+ needed, 100+ to trust it).")
        L.append("✅ Positive expectancy: the system makes money per trade over time." if e["expectancy_r"] > 0
                 else "❌ Zero/negative expectancy: no position size can fix this - change the system.")
        L.append(f"1R ≈ {risk_pct:g}% of the account at your default risk, so {e['expectancy_r']:+.2f}R ≈ "
                 f"{e['expectancy_r'] * risk_pct:+.2f}% of account per trade.")
        return "\n".join(L)
    if cmd == "drawdown":
        rp = num(a[0], risk_pct) if a else risk_pct
        L = ["📉 DRAWDOWN", "━━━━━━━━━━━━━━━━━━━━"]
        if history_r:
            dd = max_drawdown(history_r, rp)
            L += [f"Your {len(history_r)} closed trades at {rp:g}% risk each:",
                  f"Max drawdown: {dd['max_dd_r']:.1f}R ≈ {dd.get('max_dd_pct', 0):.1f}% of account"]
        else:
            L.append("No closed trades yet - table below shows what any drawdown demands.")
        L += ["", "Gain needed to recover from a drawdown (it is NOT symmetrical):"]
        for x in (10, 20, 30, 40, 50, 60, 70, 80, 90):
            L.append(f"• -{x}% → +{recovery_needed(x):,.0f}% needed")
        L.append("\nThis is why risk per trade must stay small: deep drawdowns are almost impossible to climb out of.")
        return "\n".join(L)
    if cmd == "ruin":
        if len(a) >= 3:
            wr, rr, rp = num(a[0]) / 100, num(a[1]), num(a[2])
            ruin_dd = num(a[3], 50.0) if len(a) > 3 else 50.0
            src = f"win rate {wr * 100:g}%, R:R 1:{rr:g}, {rp:g}% risk per trade"
        else:
            ts = trade_stats(history_r)
            if not ts or ts["avg_loss_r"] <= 0:
                return ("Probability of suffering a deep drawdown.\nUsage: /ruin WIN% RR RISK% [DRAWDOWN%]\n"
                        "Example: /ruin 45 2 1   (45% win rate, 1:2 R:R, risk 1% per trade; ruin = a 50% drawdown)")
            wr, rr, rp, ruin_dd = ts["win_rate"] / 100, ts["avg_win_r"] / ts["avg_loss_r"], risk_pct, 50.0
            src = f"your history ({ts['n']} trades): win rate {wr * 100:.0f}%, avg R:R 1:{rr:.2f}, {rp:g}% risk"
        if not (0 < wr < 1) or rr is None or rr <= 0 or not rp or rp <= 0:
            return "Win rate must be between 0 and 100, R:R and risk above 0. Example: /ruin 45 2 1"
        r = risk_of_ruin(wr, rr, rp, ruin_dd)
        L = ["☠️ RISK OF RUIN (simulated, 4,000 runs × 200 trades)", "━━━━━━━━━━━━━━━━━━━━", f"Assumption: {src}",
             f"Chance of a {ruin_dd:g}% drawdown: {r['ruin_prob']:.1f}%",
             f"Typical worst drawdown: {r['dd_median']:.1f}% (bad luck, 95th percentile: {r['dd_p95']:.1f}%)",
             f"Median account after 200 trades: {r['median_final'] * 100:.0f}% of the start | expectancy {r['expectancy_r']:+.2f}R"]
        if r["expectancy_r"] <= 0:
            L.append("❌ Negative expectancy: ruin is only a matter of time at any size.")
        elif r["ruin_prob"] > 10:
            L.append(f"⚠️ Too risky. Halve the risk per trade (try {rp / 2:g}%) and re-run /ruin.")
        else:
            L.append("✅ Acceptable at this risk size. Ruin odds explode if you increase the risk per trade.")
        return "\n".join(L)
    if cmd == "leverage":
        if len(a) < 2:
            return ("Liquidation price and the highest sensible leverage.\nUsage: /leverage ENTRY LEVERAGE [long|short] [STOP%]\n"
                    "Example: /leverage 65000 10 long 2")
        entry, lev = num(a[0]), num(a[1])
        side = "short" if len(a) > 2 and a[2].lower().startswith("s") else "long"
        stop_pct = num(a[3]) if len(a) > 3 else None
        if not entry or not lev or lev < 1:
            return "Entry must be a price and leverage 1 or more. Example: /leverage 65000 10 long 2"
        lq = leverage_liquidation(entry, lev, side, fee_rate=fee_rate)
        L = ["⚙️ LEVERAGE & LIQUIDATION", "━━━━━━━━━━━━━━━━━━━━",
             f"{side.upper()} at {fmt_p(entry)} with {lev:g}x (isolated margin, approximate)",
             f"Liquidation price ≈ {fmt_p(lq['liq_price'])} - only {lq['liq_dist_pct']:.1f}% away from entry",
             f"A {lq['liq_dist_pct']:.1f}% move against you wipes out the margin; the position can be closed earlier by the exchange."]
        if stop_pct:
            safe = max_safe_leverage(stop_pct)
            ok = lq["liq_dist_pct"] >= 2 * stop_pct
            L.append(f"Your stop is {stop_pct:g}% away → " + ("liquidation is safely beyond it ✅" if ok else "⚠️ liquidation is too close to your stop") +
                     f". Highest sensible leverage for that stop: {safe:g}x.")
        L.append("Note: exchanges use slightly different maintenance-margin tiers; always check the liquidation price shown by your exchange.")
        return "\n".join(L)
    return None
