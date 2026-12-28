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
import re
import time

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
    last = st["events"][-1] if st["events"] else None
    if last and last["type"] == "CHoCH" and last["bars_ago"] <= 20 and trend in ("UP", "DOWN"):
        word = (f"NEW {'UPTREND' if trend == 'UP' else 'DOWNTREND'} - just flipped by a CHoCH, not confirmed until a "
                f"{'higher low' if trend == 'UP' else 'lower high'} holds")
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
            L.append(f"• {e['type']} {e['dir'].upper()} at {fmt_p(e['level'])} - {word}, {_candles(e['bars_ago'])} ago")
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
            L.append(f"• {b['kind']} of {b['side']} {fmt_p(b['level'])} {_candles(b['bars_ago'])} ago - {b['why']}")
    if hunts:
        h = hunts[0]
        L.append(f"🎯 Stop hunt: {h['direction'].upper()} - level {fmt_p(h['level'])} was swept, then price moved "
                 f"{h['move_atr']:.1f} ATR the other way ({_candles(h['bars_ago'])} ago).")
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


# ============================================================
# 3b. TRADE SETUP: liquidity sweep -> break of structure -> fair value gap
# ============================================================

def find_setups(d, lookback=60, bos_within=20, left=3, right=3, scalp=False):
    """LONG : a candle wicks under an untouched swing low and closes back above it (sweep), then a candle
              closes above structure (BOS / CHoCH), leaving a bullish fair value gap. SHORT is the mirror.
    Entry = middle of the gap, stop = just beyond the sweep wick. CLOSED candles only.
    Returns the newest setup per direction (newest first). status: WAITING (entry not touched yet),
    ACTIVE, TARGET, STOPPED or MISSED (price reached TP1 without touching the entry)."""
    d = prep(d)
    n = len(d)
    if n < 45:
        return []
    atr = last_atr(d)
    hi, lo, cl = d["high"].values, d["low"].values, d["close"].values
    swings = find_swings(d, left, right)
    events = structure_state(d, left, right)["events"]
    gaps = fair_value_gaps(d)
    found = {}
    for j in range(max(1, n - lookback), n):                       # later sweeps overwrite earlier ones
        for side, kind, gap_side, way in (("LONG", "L", "bullish", "up"), ("SHORT", "H", "bearish", "down")):
            s = 1 if side == "LONG" else -1
            # "adverse" / "favour" prices, so one set of comparisons serves both directions
            against, toward = (lo, hi) if s == 1 else (hi, lo)
            swept = [w["price"] for w in swings
                     if w["kind"] == kind and w["conf"] < j
                     and all(s * (x - w["price"]) >= 0 for x in against[w["i"] + 1:j])
                     and s * (against[j] - w["price"]) < 0 and s * (cl[j] - w["price"]) > 0]
            if not swept:
                continue
            level = min(swept) if s == 1 else max(swept)
            wick = float(against[j])
            brk = next((e for e in events if e["dir"] == way and j < e["i"] <= j + bos_within), None)
            if not brk or any(s * (x - wick) < 0 for x in against[j + 1:brk["i"] + 1]):
                continue
            own = [g for g in gaps if g["side"] == gap_side and j < g["i"] <= brk["i"] + 1]
            if not own:
                continue
            gap = max(own, key=lambda g: g["size_atr"])
            made = max(brk["i"], gap["i"] + 1)                      # first candle where all three exist
            entry = gap["mid"]
            stop = wick - s * 0.1 * atr
            risk = s * (entry - stop)
            if risk <= 0:
                continue
            # targets: real untouched swing liquidity on the other side if far enough, else fixed R multiples
            opp = sorted((w["price"] for w in swings
                          if w["kind"] != kind and w["conf"] <= made
                          and all(s * (w["price"] - x) >= 0 for x in toward[w["i"] + 1:made + 1])
                          and s * (w["price"] - entry) >= 1.5 * risk), key=lambda p: s * p)
            tp1 = opp[0] if opp else entry + s * 2 * risk
            tp2 = next((p for p in opp[1:] if s * (p - tp1) >= 0.5 * risk), tp1 + s * risk)
            if scalp:                                              # quick fixed targets instead of far levels
                tp1, tp2 = entry + s * risk, entry + s * 2 * risk
            status = "WAITING"
            for k in range(made + 1, n):
                if status == "WAITING":
                    if s * (against[k] - entry) <= 0:
                        status = "ACTIVE"
                    elif s * (toward[k] - tp1) >= 0:
                        status = "MISSED"
                        break
                    else:
                        continue
                    if s * (against[k] - stop) <= 0:
                        status = "STOPPED"
                        break
                    continue                                        # fill candle: target order unknown
                if s * (against[k] - stop) <= 0:
                    status = "STOPPED"
                    break
                if s * (toward[k] - tp1) >= 0:
                    status = "TARGET"
                    break
            found[side] = {
                "side": side, "status": status, "level": float(level), "wick": wick,
                "break_type": brk["type"], "break_level": brk["level"],
                "gap_top": gap["top"], "gap_bottom": gap["bottom"],
                "entry": float(entry), "stop": float(stop), "tp1": float(tp1), "tp2": float(tp2),
                "rr1": abs(tp1 - entry) / risk, "rr2": abs(tp2 - entry) / risk,
                "sweep_time": float(d["time"].iloc[j]), "made_bars_ago": n - 1 - made,
            }
    return sorted(found.values(), key=lambda x: x["made_bars_ago"])


def setup_lines(coin, tf, x):
    long = x["side"] == "LONG"
    state = {"WAITING": "⏳ Waiting for price to come back to the gap",
             "ACTIVE": "▶️ Entry already touched - do not chase",
             "TARGET": "✅ Finished: target 1 was reached",
             "STOPPED": "❌ Finished: the stop was hit",
             "MISSED": "⌛ Missed: target reached without touching the entry"}[x["status"]]
    return [f"{'🟢' if long else '🔴'} {x['side']} SETUP - {coin}/USDT {tf}",
            state,
            f"1) Liquidity sweep: wick {'below' if long else 'above'} {fmt_p(x['level'])} to {fmt_p(x['wick'])}, closed back",
            f"2) {x['break_type']}: candle close {'above' if long else 'below'} {fmt_p(x['break_level'])}",
            f"3) Fair value gap: {fmt_p(x['gap_bottom'])} - {fmt_p(x['gap_top'])}",
            f"Entry {fmt_p(x['entry'])} | Stop {fmt_p(x['stop'])}",
            f"TP1 {fmt_p(x['tp1'])} ({x['rr1']:.1f}R) | TP2 {fmt_p(x['tp2'])} ({x['rr2']:.1f}R)",
            f"Completed {_candles(x['made_bars_ago'])} ago"]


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
            "outside": "below" if pos < 0 else "above" if pos > 1 else None,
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
            notes.append("the trend is in this direction")
        elif st["events"] and st["events"][-1]["type"] == "CHoCH" and st["events"][-1]["dir"] == want:
            pts += 1
            notes.append("the trend has just started turning this way")
        swept = [b for b in breaks if b["kind"] in ("SWEEP", "FAKE BREAKOUT")
                 and ((side == "LONG" and b["side"] == "SSL") or (side == "SHORT" and b["side"] == "BSL"))]
        if swept:
            pts += 1
            notes.append("stop-losses on the other side were already taken")
        if st["events"] and st["events"][-1]["dir"] == want and st["events"][-1]["bars_ago"] <= 40:
            pts += 1
            notes.append(f"price recently broke an important level {want}ward")
        if pd_info:
            if (side == "LONG" and pd_info["zone"] == "DISCOUNT") or (side == "SHORT" and pd_info["zone"] == "PREMIUM"):
                pts += 1
                notes.append(("price is cheap compared with its recent range" if side == "LONG" else "price is expensive compared with its recent range"))
            if pd_info["in_ote"] and pd_info.get("leg") == ("up" if side == "LONG" else "down"):
                pts += 1
                notes.append("price is in a good pullback area")
        near = [o for o in obs if o["status"] != "broken" and o["side"] == ("bullish" if side == "LONG" else "bearish")
                and abs(price - o["mid"]) / price < 0.02]
        near += [f for f in fvgs if f["status"] != "filled" and f["side"] == ("bullish" if side == "LONG" else "bearish")
                 and f["bottom"] - 0.002 * price <= price <= f["top"] + 0.002 * price]
        if near:
            pts += 1
            notes.append("price is at an area where big orders moved it before")
        grade = "A+" if pts >= 5 else "B" if pts >= 3 else "weak"
        res[side] = {"score": pts, "grade": grade, "notes": notes}
    return res


def smc_lines(price, obs, fvgs, pd_info, conf):
    L = []
    if pd_info:
        L.append(f"Dealing range {fmt_p(pd_info['low'])} → {fmt_p(pd_info['high'])} | equilibrium {fmt_p(pd_info['eq'])}")
        if pd_info.get("outside"):
            L.append(f"Price is {pd_info['outside'].upper()} the whole dealing range (a breakout/breakdown) - premium/discount "
                     "does not apply until a new range forms.")
        else:
            L.append(f"Price at {pd_info['pos'] * 100:.0f}% of the range = {pd_info['zone']} "
                     f"({'cheap half of the range' if pd_info['zone'] == 'DISCOUNT' else 'expensive half of the range'})")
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
    for side, name in (("LONG", "Bullish"), ("SHORT", "Bearish")):
        c = conf[side]
        L.append(f"{name} checks lined up: {c['score']}/6 ({c['grade']})" + (" - " + ", ".join(c["notes"]) if c["notes"] else ""))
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
        a = max(int(np.searchsorted(edges, row.low, side="right")) - 1, 0)
        a = min(a, bins - 1)
        b = min(max(int(np.searchsorted(edges, row.high, side="left")) - 1, a), bins - 1)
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
            L.append(f"• {e['type']} ({e['side']}) {_candles(e['bars_ago'])} ago, volume {e['vol_ratio']:.1f}x - {e['note']}")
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
# 8. PLAIN WORDS + WHAT TO DO  (turns the data into a decision)
# ============================================================

DISCLAIMER = "Analysis from the data above - not financial advice. Always use the stop; check the chart before acting."


def _zone_candidates(side, price, obs, fvgs, pdi):
    """Possible entry zones on the correct side of price: order block > FVG > OTE."""
    want = "bullish" if side == "LONG" else "bearish"
    out = []
    for o in obs:
        if o["side"] == want and o["status"] != "broken":
            out.append({"name": "order block", "bottom": o["bottom"], "top": o["top"], "prio": 1,
                        "note": f"{o['status']} order block"})
    for f in fvgs:
        if f["side"] == want and f["status"] != "filled":
            out.append({"name": "fair value gap", "bottom": f["bottom"], "top": f["top"], "prio": 2, "note": f"{f['status']} fair value gap"})
    if pdi and pdi.get("leg") == ("up" if side == "LONG" else "down"):
        out.append({"name": "OTE zone", "bottom": pdi["ote_low"], "top": pdi["ote_high"], "prio": 3, "note": "62-79% retracement (OTE)"})
    keep = []
    for z in out:
        if side == "LONG" and z["bottom"] <= price * 1.003 and (price - z["top"]) / price < 0.06:
            keep.append(z)
        elif side == "SHORT" and z["top"] >= price * 0.997 and (z["bottom"] - price) / price < 0.06:
            keep.append(z)
    return keep


def _pick_zone(side, price, cands):
    if not cands:
        return None

    def dist(z):
        if z["bottom"] <= price <= z["top"]:
            return 0.0
        return (price - z["top"]) if side == "LONG" else (z["bottom"] - price)
    best = sorted(cands, key=lambda z: (dist(z) > 0, z["prio"], abs(dist(z))))[0]
    overlap = []
    for z in cands:                                   # other KINDS of zone stacked on top of the chosen one
        if z is not best and z["name"] != best["name"] and z["bottom"] <= best["top"] and z["top"] >= best["bottom"] \
                and z["name"] not in overlap:
            overlap.append(z["name"])
    best = dict(best, inside=best["bottom"] <= price <= best["top"], overlaps=overlap)
    return best


def _targets(side, entry, risk, pools, st, vp, atr):
    """Targets = real liquidity first (equal highs/lows, swing extremes, POC), measured move as a fallback."""
    d = 1 if side == "LONG" else -1
    cands = []
    for p in pools:
        if not p["swept"] and ((side == "LONG" and p["side"] == "BSL") or (side == "SHORT" and p["side"] == "SSL")):
            lab = (f"equal {'highs' if side == 'LONG' else 'lows'} x{p['touches']}" if p["equal"] else
                   f"swing {'high' if side == 'LONG' else 'low'}") + " (liquidity)"
            cands.append((p["price"], lab))
    if vp and (vp["poc"] - entry) * d > 0:
        cands.append((vp["poc"], "volume POC"))
    cands = sorted([c for c in cands if (c[0] - entry) * d > 0], key=lambda c: (c[0] - entry) * d)
    out, last_r = [], 0.0
    for k, (mn, fb) in enumerate(((1.2, 1.5), (2.2, 3.0))):
        pick = None
        for price, lab in cands:
            r = (price - entry) * d / risk
            if r >= max(mn, last_r + 0.4) and not any(abs(price - o["price"]) < 1e-12 for o in out):
                pick = {"price": price, "label": lab}
                break
        if pick is None:
            pick = {"price": entry + d * risk * max(fb, last_r + 0.8), "label": "measured move (no liquidity level there)"}
        pick["rr"] = (pick["price"] - entry) * d / risk
        out.append(pick)
        last_r = pick["rr"]
    return out


def what_to_do(price, st, pools, br, hunts, obs, fvgs, pdi, conf, mtf=None, combo=None, reg=None, at=None, cvd=None, vp=None):
    """The decision: action, confidence, plain-English reasons, a concrete plan (zone / stop / targets) or what to wait for."""
    atr = st.get("atr") or (at["atr"] if at else price * 0.01)
    pts = {"LONG": conf["LONG"]["score"], "SHORT": conf["SHORT"]["score"]}
    why = {"LONG": list(conf["LONG"]["notes"]), "SHORT": list(conf["SHORT"]["notes"])}
    cautions = []
    if mtf:
        if mtf["label"] == "BULLISH":
            pts["LONG"] += 2
            why["LONG"].append("the bigger charts are going up")
        elif mtf["label"] == "BEARISH":
            pts["SHORT"] += 2
            why["SHORT"].append("the bigger charts are going down")
    if combo:
        v = combo["verdict"]
        if v.startswith("🟢"):
            pts["LONG"] += 1
            why["LONG"].append("futures traders are opening new buys, not overcrowded")
        elif v.startswith("🔴"):
            pts["SHORT"] += 1
            why["SHORT"].append("futures traders are opening new sells, not overcrowded")
        if "CROWDED LONG" in v:
            pts["LONG"] -= 1
            cautions.append("too many traders are already buying - a sudden drop can happen")
        elif "CROWDED SHORT" in v:
            pts["SHORT"] -= 1
            cautions.append("too many traders are already selling - a sudden jump up can happen")
    if cvd:
        if cvd["delta_ratio10"] > 0.1:
            pts["LONG"] += 1
            why["LONG"].append("buyers are more active right now")
        elif cvd["delta_ratio10"] < -0.1:
            pts["SHORT"] += 1
            why["SHORT"].append("sellers are more active right now")
        if cvd["divergence"] == "bearish":
            pts["LONG"] -= 1
            cautions.append("price went up but buying is weak - the rise may not last")
        elif cvd["divergence"] == "bullish":
            pts["SHORT"] -= 1
            cautions.append("price went down but selling is weak - the fall may not last")
    if reg and reg["name"].startswith("SQUEEZE"):
        cautions.append("market is very quiet - a big move can start any time, use a small amount")
    elif reg and reg["name"].startswith("VOLATILE"):
        cautions.append("price swings are very big - use a small amount and do not chase")

    edge = pts["LONG"] - pts["SHORT"]
    side = "LONG" if edge > 0 else "SHORT" if edge < 0 else None
    strength = max(pts.values())
    quality = None
    if side:
        e = abs(edge)
        quality = "A" if strength >= 7 and e >= 3 else "B" if strength >= 5 and e >= 2 else "C" if strength >= 3 and e >= 1 else None
    res = {"side": side if quality else None, "quality": quality, "points": pts, "cautions": cautions, "plan": None,
           "wait_for": [], "why": [], "atr": atr}

    def wait_for_triggers():
        w = []
        hi, lo = st.get("last_high"), st.get("last_low")
        if pdi:
            if st["trend"] == "UP" and pdi["zone"] == "PREMIUM":
                w.append(f"price to pull back into the discount / OTE area {fmt_p(pdi['ote_low'])} - {fmt_p(pdi['ote_high'])} (then look for a bullish candle)")
            elif st["trend"] == "DOWN" and pdi["zone"] == "DISCOUNT":
                w.append(f"price to rally into the premium / OTE area {fmt_p(pdi['ote_low'])} - {fmt_p(pdi['ote_high'])} (then look for a bearish candle)")
        if st["trend"] == "UP" and st.get("protected"):
            w.append(f"a candle CLOSE below {fmt_p(st['protected']['price'])} would flip the trend (CHoCH) - until then dips are for buying, not shorting")
        elif st["trend"] == "DOWN" and st.get("protected"):
            w.append(f"a candle CLOSE above {fmt_p(st['protected']['price'])} would flip the trend (CHoCH) - until then rallies are for selling, not buying")
        elif st["trend"] == "RANGE" and hi and lo:
            w.append(f"a candle CLOSE above {fmt_p(hi['price'])} (bullish breakout) or below {fmt_p(lo['price'])} (bearish breakdown), "
                     "ideally on above-average volume")
        up = sorted([p for p in pools if not p["swept"] and p["side"] == "BSL" and p["price"] > price], key=lambda p: p["price"])
        dn = sorted([p for p in pools if not p["swept"] and p["side"] == "SSL" and p["price"] < price], key=lambda p: -p["price"])
        if up and dn:
            w.append(f"a sweep of liquidity at {fmt_p(up[0]['price'])} or {fmt_p(dn[0]['price'])} followed by a rejection candle (stop hunt = best reversal entry)")
        return w[:3]

    if not res["side"]:
        res["why"] = ["buyers and sellers signals are mixed, no side is clearly stronger"]
        res["wait_for"] = wait_for_triggers()
        return res

    side = res["side"]
    res["why"] = why[side][:5]
    if st["trend"] == ("DOWN" if side == "LONG" else "UP"):
        cautions.insert(0, "this trade goes AGAINST the current direction - higher risk")
    zone = _pick_zone(side, price, _zone_candidates(side, price, obs, fvgs, pdi))
    if not zone:
        res["side"], res["quality"] = None, None
        res["why"] = [f"slight lean to {'buying' if side == 'LONG' else 'selling'}, but there is no good entry price nearby"]
        res["wait_for"] = wait_for_triggers()
        return res
    d = 1 if side == "LONG" else -1
    entry = price if zone["inside"] else (zone["top"] if side == "LONG" else zone["bottom"]) * 0.5 + (zone["bottom"] if side == "LONG" else zone["top"]) * 0.5
    stop = (zone["bottom"] - 0.6 * atr) if side == "LONG" else (zone["top"] + 0.6 * atr)
    risk = (entry - stop) * d
    if risk <= 0:
        res["side"], res["quality"] = None, None
        res["wait_for"] = wait_for_triggers()
        return res
    tg = _targets(side, entry, risk, pools, st, vp, atr)
    if risk / atr > 3.5:
        cautions.append("the stop loss is far away - use a small amount")
    if not zone["inside"] and abs(entry - price) / price > 0.04:
        cautions.append(f"the entry area is {abs(entry - price) / price * 100:.1f}% away - price may never reach it")
    status = ("live" if zone["inside"] else "pullback")
    res["plan"] = {"side": side, "zone": zone, "entry": entry, "stop": stop, "targets": tg, "status": status,
                   "risk_pct": risk / entry * 100, "rr1": tg[0]["rr"], "rr2": tg[1]["rr"]}
    return res


def nearest_levels(price, st, pools):
    """(support below, resistance above) - the closest real levels, or None."""
    above = [p["price"] for p in pools if not p["swept"] and p["side"] == "BSL"]
    below = [p["price"] for p in pools if not p["swept"] and p["side"] == "SSL"]
    above += [x["price"] for x in (st.get("last_high"),) if x]
    below += [x["price"] for x in (st.get("last_low"),) if x]
    return (max([x for x in below if x < price], default=None),
            min([x for x in above if x > price], default=None))


def _candles(n):
    return f"{n} candle{'s' if n != 1 else ''}"


def _t(lang, en, ur):
    """Pick the English or the Urdu wording of one sentence."""
    return ur if lang == "ur" else en


def market_now(st, price, reg=None, mtf=None, lang="en"):
    """How the market is behaving, in everyday words (describes only - never says buy / sell / wait)."""
    trend = st["trend"]
    L = [{"UP": _t(lang, "🟢 GOING UP - buyers are stronger (each high and low is higher than before).",
                   "🟢 اوپر جا رہی ہے - خریدار مضبوط ہیں (ہر نیا اونچا اور نیچا پہلے سے بلند ہے)۔"),
          "DOWN": _t(lang, "🔴 GOING DOWN - sellers are stronger (each high and low is lower than before).",
                     "🔴 نیچے جا رہی ہے - بیچنے والے مضبوط ہیں (ہر نیا اونچا اور نیچا پہلے سے کم ہے)۔")}.get(
              trend, _t(lang, "🟡 SIDEWAYS - no clear winner between buyers and sellers.",
                        "🟡 سائیڈ ویز - خریداروں اور بیچنے والوں میں کوئی واضح فاتح نہیں۔"))]
    ev = st["events"][-1] if st["events"] else None
    if ev and ev["type"] == "CHoCH" and ev["bars_ago"] <= 15:
        up = ev["dir"] == "up"
        L.append(_t(lang, f"🔄 Early sign of a turn: price broke {ev['dir']}ward {_candles(ev['bars_ago'])} ago. Not confirmed yet.",
                    f"🔄 رخ بدلنے کی ابتدائی علامت: قیمت {ev['bars_ago']} کینڈل پہلے {'اوپر' if up else 'نیچے'} کی طرف ٹوٹی۔ ابھی تصدیق نہیں ہوئی۔"))
    if mtf:
        L.append({"BULLISH": _t(lang, "Bigger picture: mostly UP.", "بڑی تصویر: زیادہ تر اوپر۔"),
                  "BEARISH": _t(lang, "Bigger picture: mostly DOWN.", "بڑی تصویر: زیادہ تر نیچے۔")}.get(
            mtf["label"], _t(lang, "Bigger picture: mixed (timeframes disagree).", "بڑی تصویر: ملی جلی (ٹائم فریم متفق نہیں)۔")))
    if reg:
        if reg["name"].startswith("SQUEEZE"):
            L.append(_t(lang, "Price is very quiet - a big move may be coming.", "قیمت بہت پرسکون ہے - بڑی حرکت آ سکتی ہے۔"))
        elif reg["name"].startswith("VOLATILE"):
            L.append(_t(lang, "Price is swinging hard - risk is high.", "قیمت بہت تیزی سے ہل رہی ہے - خطرہ زیادہ ہے۔"))
    return L


def next_lines(price, st, pools, plan=None):
    """'If price does this -> that' scenarios. Without a plan these only describe the chart."""
    L = ["🔮 WHAT CAN HAPPEN NEXT"]
    if plan:                                   # only the Sheet passes a plan
        long = plan["dir"] > 0
        z_txt, t1 = plan.get("zone_txt"), plan["tp1"]
        L.append(f"✅ A candle closes {'up' if long else 'down'} from here and holds → the idea is working. First goal {fmt_p(t1)}.")
        L.append(f"❌ A candle closes {'below' if long else 'above'} {fmt_p(plan['stop'])} → the idea is wrong, get out.")
        return L
    sup, res = nearest_levels(price, st, pools)
    L.append(f"⬆️ Candle closes above {fmt_p(res)} → buyers take control, price can go higher." if res is not None
             else "⬆️ No clear ceiling above - a new high has to form first.")
    L.append(f"⬇️ Candle closes below {fmt_p(sup)} → sellers take control, price can go lower." if sup is not None
             else "⬇️ No clear floor below - a new low has to form first.")
    if sup is not None and res is not None:
        L.append(f"↔️ Price stays between {fmt_p(sup)} and {fmt_p(res)} → sideways movement.")
    return L





# ---- short "in plain words" + "what to do" for the single-topic reports ----

def plain_structure(st, price, lang="en"):
    """(what it shows, what it means). Pro Data pages EXPLAIN - the buy / sell / wait call lives on the Sheet only."""
    trend, prot = st["trend"], st.get("protected")
    ev = st["events"][-1] if st["events"] else None
    turning = bool(ev and ev["type"] == "CHoCH" and ev["bars_ago"] <= 15)
    level = fmt_p(prot["price"]) if prot else None
    if turning:
        up = ev["dir"] == "up"
        mean = [_t(lang, f"The old {'down' if up else 'up'} trend just lost its grip. A turn is only trusted after a small {'dip' if up else 'bounce'} holds.",
                   f"پرانا {'نیچے' if up else 'اوپر'} کا رجحان کمزور پڑ گیا ہے۔ رخ بدلنے پر تب بھروسا ہوتا ہے جب ایک چھوٹی {'گراوٹ' if up else 'اچھال'} قائم رہے۔")]
    elif trend == "UP":
        mean = [_t(lang, "Buyers keep winning: dips have been bought each time.", "خریدار جیت رہے ہیں: ہر گراوٹ پر خریداری آئی ہے۔")]
        if level:
            mean.append(_t(lang, f"If a candle closes below {level}, this up trend is broken.", f"اگر کوئی کینڈل {level} سے نیچے بند ہو تو یہ اوپر کا رجحان ٹوٹ جاتا ہے۔"))
    elif trend == "DOWN":
        mean = [_t(lang, "Sellers keep winning: bounces have been sold each time.", "بیچنے والے جیت رہے ہیں: ہر اچھال پر فروخت آئی ہے۔")]
        if level:
            mean.append(_t(lang, f"If a candle closes above {level}, this down trend is broken.", f"اگر کوئی کینڈل {level} سے اوپر بند ہو تو یہ نیچے کا رجحان ٹوٹ جاتا ہے۔"))
    else:
        mean = [_t(lang, "Price is moving inside a range. A trend starts only when it closes clearly outside the range.",
                   "قیمت ایک دائرے کے اندر گھوم رہی ہے۔ رجحان تب شروع ہوتا ہے جب وہ دائرے سے باہر واضح طور پر بند ہو۔")]
    return [], mean


def plain_liquidity(price, pools, br, hunts, lang="en"):
    say = [_t(lang, "Many traders place stop-losses just above highs and below lows. Price often goes there first.",
              "بہت سے ٹریڈر اپنے اسٹاپ لاس اونچائیوں کے اوپر اور نچلائیوں کے نیچے رکھتے ہیں۔ قیمت اکثر پہلے وہیں جاتی ہے۔")]
    if hunts:
        h = hunts[0]
        up = h["direction"] == "bullish"
        mean = [_t(lang, f"Stop-losses were just taken at {fmt_p(h['level'])} and price turned {'up' if up else 'down'}. "
                         "A stop hunt like this often marks the end of that push.",
                   f"{fmt_p(h['level'])} پر اسٹاپ لاس لے لیے گئے اور قیمت {'اوپر' if up else 'نیچے'} پلٹ گئی۔ ایسا اسٹاپ ہنٹ اکثر اس زور کا اختتام ہوتا ہے۔")]
    elif br:
        b = br[0]
        if b["kind"] == "GENUINE BREAKOUT":
            mean = [_t(lang, f"Price really broke {fmt_p(b['level'])} and held. This is a true breakout, not a trap.",
                       f"قیمت نے {fmt_p(b['level'])} واقعی توڑا اور وہیں ٹکی رہی۔ یہ سچا بریک آؤٹ ہے، جال نہیں۔")]
        elif b["kind"] in ("SWEEP", "FAKE BREAKOUT"):
            mean = [_t(lang, f"The break of {fmt_p(b['level'])} failed and price came back. The rejection matters more than the break.",
                       f"{fmt_p(b['level'])} کا بریک ناکام ہوا اور قیمت واپس آ گئی۔ بریک سے زیادہ اہم یہ رد ہونا ہے۔")]
        else:
            mean = [_t(lang, f"{fmt_p(b['level'])} was just broken. The next candle close shows if it holds.",
                       f"{fmt_p(b['level'])} ابھی ٹوٹا ہے۔ اگلی کینڈل کا بند ہونا بتائے گا کہ یہ قائم رہتا ہے یا نہیں۔")]
    else:
        mean = [_t(lang, "No fresh liquidity grab. The levels below are where stops are likely sitting.",
                   "کوئی تازہ لیکویڈیٹی گرب نہیں ہوا۔ نیچے دیے گئے لیول وہ جگہیں ہیں جہاں اسٹاپ لاس ہونے کا امکان ہے۔")]
    mean.append(_t(lang, "Stop-losses placed exactly on an obvious high or low are easy targets.",
                   "کسی واضح اونچائی یا نچلائی پر عین رکھے گئے اسٹاپ لاس آسان نشانہ بنتے ہیں۔"))
    return say, mean


def plain_smc(price, pdi, conf, lang="en"):
    if not pdi:
        return [_t(lang, "Not enough data yet to say if price is cheap or expensive.", "ابھی اتنا ڈیٹا نہیں کہ بتایا جا سکے قیمت سستی ہے یا مہنگی۔")], []
    if pdi.get("outside"):
        o = pdi["outside"]
        return [_t(lang, f"Price has broken {o} its recent range.", f"قیمت اپنے حالیہ دائرے سے {'اوپر' if o == 'above' else 'نیچے'} نکل چکی ہے۔")], \
               [_t(lang, "Cheap / expensive does not apply until a new range forms.", "نیا دائرہ بننے تک سستی/مہنگی کا حساب لاگو نہیں ہوتا۔")]
    cheap = pdi["zone"] == "DISCOUNT"
    say = [_t(lang, f"Price is {'CHEAP' if cheap else 'EXPENSIVE'} right now compared with its recent range ({pdi['pos'] * 100:.0f}% from the bottom).",
              f"قیمت اپنے حالیہ دائرے کے مقابلے میں اس وقت {'سستی' if cheap else 'مہنگی'} ہے (نچلی حد سے {pdi['pos'] * 100:.0f}% اوپر)۔")]
    mean = [_t(lang, "Big players tend to buy in the cheap half and sell in the expensive half of a range.",
               "بڑے کھلاڑی عموماً دائرے کے سستے حصے میں خریدتے اور مہنگے حصے میں بیچتے ہیں۔")]
    return say, mean


def plain_flow(cvd, vp, ae, book, lang="en"):
    r = cvd["delta_ratio10"]
    est = "" if cvd["real"] else _t(lang, " (estimated)", " (اندازہ)")
    say = [_t(lang, "Right now " + ("BUYERS are more active." if r > 0.1 else "SELLERS are more active." if r < -0.1 else
                                   "buying and selling are about equal.") + est,
              "اس وقت " + ("خریدار زیادہ سرگرم ہیں۔" if r > 0.1 else "بیچنے والے زیادہ سرگرم ہیں۔" if r < -0.1 else
                           "خرید اور فروخت تقریباً برابر ہے۔") + est)]
    if vp:
        where = "above" if vp["price"] > vp["vah"] else "below" if vp["price"] < vp["val"] else "inside"
        wur = {"above": "اوپر", "below": "نیچے", "inside": "اندر"}[where]
        say.append(_t(lang, f"Price is {where} the busiest trading area ({fmt_p(vp['val'])} - {fmt_p(vp['vah'])}).",
                      f"قیمت سب سے مصروف ٹریڈنگ علاقے ({fmt_p(vp['val'])} - {fmt_p(vp['vah'])}) کے {wur} ہے۔"))
    mean = []
    if cvd["divergence"] == "bearish":
        mean.append(_t(lang, "Price rose but buying is weak - the rise may be running out of fuel.", "قیمت بڑھی مگر خریداری کمزور ہے - یہ اضافہ تھک سکتا ہے۔"))
    elif cvd["divergence"] == "bullish":
        mean.append(_t(lang, "Price fell but selling is weak - the fall may be running out of fuel.", "قیمت گری مگر فروخت کمزور ہے - یہ گراوٹ تھک سکتی ہے۔"))
    elif vp and vp["price"] > vp["vah"] and r > 0.1:
        mean.append(_t(lang, f"Buyers are in control above the busy area; {fmt_p(vp['vah'])} is the level to watch if price dips back.",
                       f"مصروف علاقے کے اوپر خریدار قابو میں ہیں؛ اگر قیمت واپس آئے تو {fmt_p(vp['vah'])} دیکھنے والا لیول ہے۔"))
    elif vp and vp["price"] < vp["val"] and r < -0.1:
        mean.append(_t(lang, f"Sellers are in control below the busy area; {fmt_p(vp['val'])} is the level to watch if price bounces.",
                       f"مصروف علاقے کے نیچے بیچنے والے قابو میں ہیں؛ اگر قیمت اچھلے تو {fmt_p(vp['val'])} دیکھنے والا لیول ہے۔"))
    elif vp and vp["val"] <= vp["price"] <= vp["vah"]:
        mean.append(_t(lang, f"Price is in its normal trading area; the edges ({fmt_p(vp['val'])} and {fmt_p(vp['vah'])}) are where reactions usually happen.",
                       f"قیمت اپنے معمول کے ٹریڈنگ علاقے میں ہے؛ کناروں ({fmt_p(vp['val'])} اور {fmt_p(vp['vah'])}) پر ردعمل عموماً ہوتا ہے۔"))
    recent = sorted(ae, key=lambda e: e["bars_ago"])
    if recent and recent[0]["bars_ago"] <= 5:
        mean.append(_t(lang, "The latest big move met strong resistance or is getting tired.", "تازہ بڑی حرکت کو سخت مزاحمت ملی ہے یا وہ تھک رہی ہے۔"))
    if book and book["spread_bps"] > 5:
        mean.append(_t(lang, "Few orders in the book: market orders will cost extra; limit orders cost less.", "آرڈر بک میں آرڈر کم ہیں: مارکیٹ آرڈر مہنگا پڑے گا، لمٹ آرڈر سستا۔"))
    return say, mean or [_t(lang, "No clear signal from buying and selling pressure.", "خرید و فروخت کے دباؤ سے کوئی واضح اشارہ نہیں مل رہا۔")]


def plain_perp(combo, funding, pc, oc, lang="en"):
    v = combo["verdict"]
    if v.startswith("🟢"):
        say, mean = _t(lang, "🟢 New money is coming in to BUY, and it is not overcrowded.", "🟢 نیا پیسہ خریدنے آ رہا ہے اور بھیڑ زیادہ نہیں۔"), \
            _t(lang, "A healthy sign: the move is backed by new positions, not by panic.", "یہ صحت مند علامت ہے: حرکت کے پیچھے نئی پوزیشنیں ہیں، گھبراہٹ نہیں۔")
    elif v.startswith("🔴"):
        say, mean = _t(lang, "🔴 New money is coming in to SELL.", "🔴 نیا پیسہ بیچنے آ رہا ہے۔"), \
            _t(lang, "Bearish pressure is building with fresh positions.", "نئی پوزیشنوں کے ساتھ مندی کا دباؤ بڑھ رہا ہے۔")
    elif "CROWDED LONG" in v:
        say, mean = _t(lang, "⚠️ Too many traders are buying. A sudden drop can happen.", "⚠️ بہت زیادہ ٹریڈر خرید رہے ہیں۔ اچانک گراوٹ آ سکتی ہے۔"), \
            _t(lang, "When one side is this crowded, a small push the other way can force many of them out.", "جب ایک طرف اتنی بھیڑ ہو تو دوسری طرف کا چھوٹا دھکا بہتوں کو نکلنے پر مجبور کر دیتا ہے۔")
    elif "CROWDED SHORT" in v:
        say, mean = _t(lang, "⚠️ Too many traders are selling. A sudden jump up can happen.", "⚠️ بہت زیادہ ٹریڈر بیچ رہے ہیں۔ اچانک اچھال آ سکتا ہے۔"), \
            _t(lang, "When one side is this crowded, a small push the other way can force many of them out.", "جب ایک طرف اتنی بھیڑ ہو تو دوسری طرف کا چھوٹا دھکا بہتوں کو نکلنے پر مجبور کر دیتا ہے۔")
    elif v.startswith("🟠"):
        up = "Bullish" in v
        say = _t(lang, f"🟠 Market leans {'UP' if up else 'DOWN'} but is getting crowded.", f"🟠 مارکیٹ {'اوپر' if up else 'نیچے'} کی طرف جھکی ہے مگر بھیڑ بڑھ رہی ہے۔")
        mean = _t(lang, "Crowded moves often pause or reverse sooner than expected.", "بھیڑ والی حرکتیں اکثر توقع سے پہلے رک یا پلٹ جاتی ہیں۔")
    else:
        say, mean = _t(lang, "⚪ Futures traders show no clear direction.", "⚪ فیوچرز ٹریڈر کوئی واضح سمت نہیں دکھا رہے۔"), \
            _t(lang, "This page alone does not give a view. The Sheet combines everything.", "یہ صفحہ اکیلا کوئی رائے نہیں دیتا۔ شیٹ سب کچھ ملا کر نتیجہ دیتی ہے۔")
    out = [mean]
    if any("cascade" in f.lower() or "squeeze" in f.lower() for f in combo["flags"]):
        out.append(_t(lang, "Forced closing of trades may be happening - prices can jump around until it calms down.",
                      "ہو سکتا ہے ٹریڈ زبردستی بند ہو رہے ہوں - جب تک صورتحال پرسکون نہ ہو قیمت اچھل کود کر سکتی ہے۔"))
    return [say], out


def plain_mtf(m, reg, lang="en"):
    nar = m["narrative"]
    say = {"BULLISH": _t(lang, "🟢 Most timeframes are going UP.", "🟢 زیادہ تر ٹائم فریم اوپر جا رہے ہیں۔"),
           "BEARISH": _t(lang, "🔴 Most timeframes are going DOWN.", "🔴 زیادہ تر ٹائم فریم نیچے جا رہے ہیں۔")}.get(
        m["label"], _t(lang, "🟡 Timeframes do not agree.", "🟡 ٹائم فریم آپس میں متفق نہیں۔"))
    if nar.startswith("ALIGNED"):
        mean = [_t(lang, "Short and long charts point the same way - the cleanest situation.", "چھوٹے اور بڑے چارٹ ایک ہی سمت میں ہیں - یہ سب سے صاف صورتحال ہے۔")]
    elif nar.startswith("COUNTER"):
        mean = [_t(lang, "The short-term move is against the big trend, so it is more likely a pullback than a new trend.",
                   "مختصر مدت کی حرکت بڑے رجحان کے خلاف ہے، اس لیے یہ نئے رجحان سے زیادہ ایک وقتی واپسی لگتی ہے۔")]
    else:
        mean = [_t(lang, "The short-term chart has not decided yet; the big chart sets the direction.", "مختصر مدت کے چارٹ نے ابھی فیصلہ نہیں کیا؛ سمت بڑا چارٹ طے کرتا ہے۔")]
    return [say], mean



# ============================================================
# 8b. ONE FINAL VERDICT  (reports, chart analysis, coin cards and the Pro Sheet all show THIS object)
# ============================================================

TF_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
VALID_BARS = {"5m": 6, "15m": 4, "30m": 4, "1h": 4, "4h": 3, "1d": 2, "1w": 2}   # how many candles a verdict stays fresh
AGREEMENT_NOTE = "how strongly our checks point the same way - NOT the chance of winning"
ACTION_UR = {"BUY": "🟢 خریداری کا موقع (BUY)", "SELL": "🔴 فروخت کا موقع (SELL)",
             "WAIT": "🟡 ابھی رکیں (WAIT)", "NO TRADE": "⛔ ٹریڈ نہ کریں (NO TRADE)"}
ACTION_ICON = {"BUY": "🟢", "SELL": "🔴", "WAIT": "🟡", "NO TRADE": "⛔"}


def verdict_valid_until(now, tf, bars=None):
    """A verdict is a statement about the CLOSED candles. It stays fresh for a few candles after the next close."""
    sec = TF_SECONDS.get(tf, 3600)
    n = VALID_BARS.get(tf, 4) if bars is None else bars
    return (int(now) // sec + 1) * sec + (n - 1) * sec


def agreement_bar(n):
    k = max(0, min(5, int(round((n or 0) / 20))))
    return "▰" * k + "▱" * (5 - k)


def _fmt_utc(ts):
    return time.strftime("%d %b %H:%M UTC", time.gmtime(ts))


def _norm_card_plan(p):
    if not p:
        return None
    return {"dir": p["dir"], "entry": p["entry"], "stop": p["stop"], "tp1": p["tp1"], "tp2": p["tp2"],
            "rr1": p.get("rr1"), "rr2": p.get("rr2"), "stop_pct": p.get("stop_pct"), "source": "indicators"}


def _norm_struct_plan(wd):
    p = (wd or {}).get("plan")
    if not p:
        return None
    t = p["targets"]
    return {"dir": 1 if p["side"] == "LONG" else -1, "entry": p["entry"], "stop": p["stop"], "tp1": t[0]["price"],
            "tp2": t[1]["price"], "rr1": t[0]["rr"], "rr2": t[1]["rr"], "stop_pct": p["risk_pct"], "source": "structure",
            "zone_txt": f"{fmt_p(p['zone']['bottom'])} - {fmt_p(p['zone']['top'])}"}


def structure_view(df, dfs=None):
    """Smart-money read of CLOSED candles (+ optional {tf: df} for the multi-timeframe part).
    Uses only candle data, so every surface that calls it with the same candles gets the same answer."""
    d = prep(df)
    if len(d) < 40:
        return None
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    pools = liquidity_pools(d)
    br = classify_breaks(d, pools)
    hunts = stop_hunts(d, br)
    obs, fvgs, pdi = order_blocks(d, st), fair_value_gaps(d), premium_discount(d, st)
    conf = smc_confluence(price, st, pools, br, obs, fvgs, pdi)
    cvd, vp, ae = cvd_analysis(d), volume_profile(d), absorption_exhaustion(d)
    reg, at = market_regime(d, st), atr_stats(d)
    m = None
    if dfs:
        good = {k: v for k, v in dfs.items() if v is not None and len(v) >= 30}
        if good:
            m = mtf_alignment(good)
    wd = what_to_do(price, st, pools, br, hunts, obs, fvgs, pdi, conf, m, None, reg, at, cvd, vp)
    strength = max(wd["points"].values()) if wd.get("points") else 0
    # direction of the structure read, even when no entry zone is nearby (the zone only matters for a stand-alone plan)
    pts = wd["points"]
    edge = pts["LONG"] - pts["SHORT"]
    side = "BUY" if (edge >= 1 and pts["LONG"] >= 3) else "SELL" if (edge <= -1 and pts["SHORT"] >= 3) else None
    return {"wd": wd, "st": st, "pools": pools, "br": br, "hunts": hunts, "obs": obs, "fvgs": fvgs, "pdi": pdi,
            "conf": conf, "cvd": cvd, "vp": vp, "ae": ae, "reg": reg, "at": at, "mtf": m, "price": price,
            "side": side or "WAIT", "agreement": int(max(0, min(100, strength * 10)))}


def merge_verdict(card, view, tf, now=None, mode="spot", coin="", event=None):
    """THE decision. card = result of the indicator engine (bot.card_decide), view = structure_view().
    A BUY / SELL is issued only when BOTH agree; safety blockers always win; anything else is WAIT."""
    now = time.time() if now is None else now
    v = {"coin": coin, "tf": tf, "mode": mode, "created": now, "valid_until": verdict_valid_until(now, tf),
         "action": "WAIT", "agreement": 0, "reasons": [], "against": [], "needs": [], "blockers": [], "plan": None,
         "sources": {"indicators": card["action"] if card else None, "structure": view["side"] if view else None},
         "score": card.get("score") if card else None}
    ca, sa = v["sources"]["indicators"], v["sources"]["structure"]
    if card and card.get("blockers"):
        v["action"], v["blockers"] = "NO TRADE", list(card["blockers"])
    elif card is None and view is None:
        v["needs"].append("not enough candle data to judge this market")
    elif card is not None and view is not None:
        if ca == "NO TRADE":
            v["action"] = "NO TRADE"
            v["blockers"] = ["the safety checks (volume, spread, news) did not pass"]
        elif ca in ("BUY", "SELL") and sa == ca:
            v["action"] = ca
        elif ca in ("BUY", "SELL") and sa in ("BUY", "SELL"):
            v["needs"].append(f"indicators say {ca} but market structure says {sa} - they disagree")
        elif ca in ("BUY", "SELL"):
            v["needs"].append(f"indicators say {ca}, but market structure has not confirmed it yet")
            v["needs"] += view["wd"].get("wait_for", [])[:2]
        elif sa in ("BUY", "SELL"):
            v["needs"].append(f"market structure leans {sa}, but the indicators have not confirmed it yet")
            v["needs"] += (card.get("needs") or [])[:2]
        else:
            v["needs"] += (card.get("needs") or [])[:2] + view["wd"].get("wait_for", [])[:1]
    elif card is not None:
        v["action"] = ca if ca in ("BUY", "SELL", "NO TRADE") else "WAIT"
        v["needs"] += card.get("needs") or []
        v["blockers"] += card.get("blockers") or []
        v["note"] = "indicators only (structure data unavailable)"
    else:
        v["action"] = sa if sa in ("BUY", "SELL") else "WAIT"
        v["needs"] += view["wd"].get("wait_for", [])
        v["note"] = "market structure only (indicator data unavailable)"

    act = v["action"]
    wd = view["wd"] if view else {}
    if act in ("BUY", "SELL"):
        mine = ("pro" if act == "BUY" else "con", "con" if act == "BUY" else "pro")
        v["reasons"] = ((card or {}).get(mine[0]) or [])[:3] + (wd.get("why") or [])[:2]
        v["against"] = ((card or {}).get(mine[1]) or [])[:2] + (wd.get("cautions") or [])[:2]
        parts = [x for x in ((card or {}).get("confidence"), view["agreement"] if view else None) if x is not None]
        v["agreement"] = int(round(sum(parts) / len(parts))) if parts else 0
        v["plan"] = _norm_card_plan((card or {}).get("plan")) or (_norm_struct_plan(wd) if view and wd.get("side") else None)
        if v["plan"] and v["plan"]["dir"] != (1 if act == "BUY" else -1):
            v["plan"] = None
    elif act == "WAIT":
        v["against"] = (wd.get("cautions") or [])[:2]
    if event and event[1] is not None and event[1] > 0:
        v["valid_until"] = min(v["valid_until"], now + event[1] * 60)
        v["event"] = event[0]
    v["valid_until"] = max(v["valid_until"], now + 60)
    return v


def verdict_from_structure(view, tf, coin="", now=None):
    """Stand-alone verdict when only candles are available (tests, offline use)."""
    return merge_verdict(None, view, tf, now=now, coin=coin)


def verdict_headline(v, fmt_time=None, lang="en"):
    fmt = fmt_time or _fmt_utc
    if lang == "ur":
        return f"{ACTION_UR[v['action']]} · {v['tf']} چارٹ · {fmt(v['valid_until'])} تک درست"
    return f"{ACTION_ICON[v['action']]} {v['action']} · {v['tf']} chart · valid until {fmt(v['valid_until'])}"


def verdict_lines(v, fmt_time=None, lang="en", now=None, with_plan=True):
    """The verdict block (plain text). Shown identically on every surface."""
    fmt = fmt_time or _fmt_utc
    now = time.time() if now is None else now
    act = v["action"]
    mins = max(0, int((v["valid_until"] - now) / 60))
    left = f"{mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"{mins}m"
    if lang == "ur":
        L = [f"🧭 حتمی فیصلہ: {ACTION_UR[act]}", f"چارٹ ٹائم فریم: {v['tf']}",
             f"درست رہنے کا وقت: {fmt(v['valid_until'])} تک (تقریباً {left})۔ اس کے بعد دوبارہ دیکھیں۔"]
        if act in ("BUY", "SELL"):
            L.append(f"سگنل اتفاق: {v['agreement']}/100 {agreement_bar(v['agreement'])} - یہ بتاتا ہے ہمارے چیک کتنے متفق ہیں، جیتنے کا امکان نہیں۔")
        elif act == "WAIT":
            L.append("ہمارے چیک ابھی ایک سمت میں متفق نہیں۔")
        else:
            L.append("حفاظتی چیک پورے نہیں ہوئے۔")
        if v.get("plan") and with_plan and act in ("BUY", "SELL"):
            p = v["plan"]
            L += [f"داخلہ: {fmt_p(p['entry'])} | اسٹاپ لاس: {fmt_p(p['stop'])} | ہدف 1: {fmt_p(p['tp1'])} | ہدف 2: {fmt_p(p['tp2'])}"]
        return L

    L = [f"🧭 FINAL VERDICT: {ACTION_ICON[act]} {act}", f"Chart timeframe: {v['tf']}",
         f"Valid until: {fmt(v['valid_until'])} (about {left} from now). After that, check again."]
    if v.get("event"):
        L.append(f"(Shortened because of: {v['event']})")
    if act in ("BUY", "SELL"):
        L.append(f"Signal agreement: {v['agreement']}/100 {agreement_bar(v['agreement'])} - {AGREEMENT_NOTE}.")
    elif act == "WAIT":
        L.append("Signal agreement: none yet - our checks do not point the same way.")
    s = v["sources"]
    if s.get("indicators") or s.get("structure"):
        L.append(f"Checks: indicators → {s.get('indicators') or 'n/a'} | chart structure → {s.get('structure') or 'n/a'}")
    if v.get("note"):
        L.append(f"Note: {v['note']}.")
    if act in ("BUY", "SELL"):
        if v["reasons"]:
            L += ["", "Why:"] + [f"• {x}" for x in v["reasons"][:4]]
        if v["against"]:
            L += ["", "Be careful:"] + [f"• {x}" for x in v["against"][:3]]
        if with_plan:
            p = v.get("plan")
            if p:
                long = p["dir"] > 0
                L += ["", "📍 LEVELS"]
                if p.get("zone_txt"):
                    L.append(f"Entry area: {p['zone_txt']}")
                L += [f"Entry price: about {fmt_p(p['entry'])}",
                      f"Stop loss: {fmt_p(p['stop'])}" + (f" (risk {p['stop_pct']:.2f}%)" if p.get("stop_pct") else "")]
                for i, key in ((1, "tp1"), (2, "tp2")):
                    mv = abs(p[key] - p["entry"]) / p["entry"] * 100
                    rr = p.get(f"rr{i}")
                    L.append(f"Target {i}: {fmt_p(p[key])} (+{mv:.1f}% move" + (f", {rr:.1f}x your risk" if rr else "") + ")")
                L.append("At target 1 take half the profit and move the stop to your entry price.")
                L.append(f"Trade size: /size {fmt_p(p['entry']).replace(',', '')} {fmt_p(p['stop']).replace(',', '')} 1")
            elif act == "SELL":
                L.append("Spot mode has no short plan: SELL here means avoid buying and consider reducing what you hold.")
    elif act == "WAIT":
        if v["needs"]:
            L += ["", "Still missing:"] + [f"• {x}" for x in v["needs"][:3]]
    else:
        if v["blockers"]:
            L += ["", "Blocked by:"] + [f"• {x}" for x in v["blockers"][:3]]
    return L


# ---------- plain-words glossary: jargon is explained where it appears ----------

GLOSS = {
    "CVD": ("net buying minus selling pressure, added up over time", "خرید اور فروخت کے دباؤ کا مجموعی فرق"),
    "OTE": ("the 62-79% pullback zone where big players often enter", "62-79% واپسی کا علاقہ جہاں بڑے کھلاڑی اکثر داخل ہوتے ہیں"),
    "CHoCH": ("first break against the trend - an early warning of a turn", "رجحان کے خلاف پہلا ٹوٹنا - رخ بدلنے کی ابتدائی تنبیہ"),
    "BOS": ("break of structure - the trend continues", "ساخت کا ٹوٹنا - رجحان جاری رہتا ہے"),
    "FVG": ("a gap left by a very fast move that price often returns to", "بہت تیز حرکت سے بچا خلا جس پر قیمت اکثر واپس آتی ہے"),
    "POC": ("the price with the most trading volume", "وہ قیمت جس پر سب سے زیادہ ٹریڈنگ ہوئی"),
    "VWAP": ("the average price weighted by volume", "حجم کے حساب سے اوسط قیمت"),
    "ATR": ("the normal size of one candle", "ایک کینڈل کا عام سائز"),
    "ADX": ("how strong a trend is, 0-100", "رجحان کتنا مضبوط ہے، 0 سے 100"),
    "RSI": ("a 0-100 momentum gauge; above 70 is stretched, below 30 is beaten down", "0 سے 100 کا رفتار پیمانہ؛ 70 سے اوپر کھنچا ہوا، 30 سے نیچے دبا ہوا"),
    "OI": ("open interest - all futures positions still open", "اوپن انٹرسٹ - فیوچرز کی تمام کھلی پوزیشنیں"),
    "SMC": ("smart-money concepts - reading where big players act", "اسمارٹ منی تصورات - بڑے کھلاڑیوں کے عمل کو پڑھنا"),
    "EQH": ("equal highs - stops pile up above them", "برابر اونچائیاں - ان کے اوپر اسٹاپ جمع ہوتے ہیں"),
    "EQL": ("equal lows - stops pile up below them", "برابر نچلائیاں - ان کے نیچے اسٹاپ جمع ہوتے ہیں"),
    "MTF": ("multi-timeframe - several chart sizes together", "کئی ٹائم فریم ایک ساتھ"),
    "R:R": ("reward compared with risk", "منافع بمقابلہ خطرہ"),
    "order block": ("the last opposite candle before a big move - big orders sat there", "بڑی حرکت سے پہلے کی آخری الٹی کینڈل - وہاں بڑے آرڈر تھے"),
    "stop hunt": ("a quick push to grab stop-losses, then a reversal", "اسٹاپ لاس اڑانے کی تیز حرکت، پھر پلٹ جانا"),
    "inducement": ("a small trap level that tempts early entries", "ایک چھوٹا جال والا لیول جو جلد داخلے پر اکساتا ہے"),
    "absorption": ("big volume but price barely moves - someone is soaking it up", "حجم زیادہ مگر قیمت نہیں ہلتی - کوئی اسے جذب کر رہا ہے"),
    "exhaustion": ("a big move running out of fuel", "بڑی حرکت کا ایندھن ختم ہونا"),
    "liquidity sweep": ("price pokes past a level to grab stops, then snaps back", "قیمت لیول سے آگے جا کر اسٹاپ لیتی ہے، پھر واپس آ جاتی ہے"),
}
_GLOSS_RX = {k: (re.compile(r"(?<![\w/-])" + re.escape(k) + r"(?![\w/-])") if k.isupper() or k in ("CHoCH", "R:R")
                 else re.compile(r"(?<![\w/-])" + re.escape(k) + r"(?![\w/-])", re.I)) for k in GLOSS}


def explain_terms(text, lang="en", skip_prefix="ℹ️", terms=None):
    """Adds a short plain-words meaning after the FIRST use of each jargon word (lines starting with ℹ️ are left alone)."""
    seen, out = set(), []
    for line in text.split("\n"):
        if line.startswith(skip_prefix):
            out.append(line)
            continue
        for k, rx in _GLOSS_RX.items():
            if k in seen or (terms is not None and k not in terms):
                continue
            for m in rx.finditer(line):
                if line[m.end():m.end() + 2] in (" (", " =", " -") or line[max(0, m.start() - 1):m.start()] == "(":
                    continue
                gl = GLOSS[k][1 if lang == "ur" else 0]
                line = line[:m.end()] + f" ({gl})" + line[m.end():]
                seen.add(k)
                break
        out.append(line)
    return "\n".join(out)


def fit_telegram(text, limit=3900):
    """Keep a page inside Telegram's message limit by shortening the DETAILS block, never the summary."""
    if len(text) <= limit:
        return text
    marker = "──── 📋 DETAILS (optional) ────"
    head, sep, tail = text.partition(marker)
    if not sep:
        return text[:limit - 1] + "…"
    foot_i = tail.rfind(DISCLAIMER)
    foot = tail[foot_i:] if foot_i >= 0 else ""
    lines = (tail[:foot_i] if foot_i >= 0 else tail).split("\n")
    while lines and len(head) + len(marker) + len("\n".join(lines)) + len(foot) + 40 > limit:
        lines.pop()
    return head + marker + "\n".join(lines) + "\n…(details shortened)\n" + foot


# ============================================================
# 9. REPORTS  (plain text, shared by both bots - the bots only fetch data and send the text)
# ============================================================

def _head(title, coin, tf, price):
    return [f"{title} - {coin} {tf}" if tf else f"{title} - {coin}", "━━━━━━━━━━━━━━━━━━━━",
            f"Price {fmt_p(price)}", ""]


UR_PAGE_NOTE = "ℹ️ یہ صفحہ صرف وضاحت کرتا ہے کہ چارٹ کیا دکھا رہا ہے۔ خریدنے، بیچنے یا رکنے کا فیصلہ صرف 🧠 Sheet پر ہوتا ہے۔"
EN_PAGE_NOTE = "ℹ️ This page only explains what the chart shows. The buy / sell / wait decision is made in ONE place: tap 🧠 Sheet."


def _wrap(head, plain, body, mean, glossary=None, st=None, price=None, pools=None, ur=None):
    """Pro Data page = what it shows + what it means (+ Urdu). It never gives the trade decision."""
    L = list(head)
    L += ["📊 MARKET NOW"] + (market_now(st, price) if st else []) + list(plain)
    L += ["", "💡 WHAT THIS MEANS (in simple English)"] + [f"• {x}" for x in mean]
    if st:
        L += [""] + next_lines(price, st, pools or [])
    L += ["", EN_PAGE_NOTE, "", "──── 📋 DETAILS (optional) ────"] + list(body)
    if glossary:
        L += ["", "ℹ️ " + glossary]
    L.append(DISCLAIMER)
    en = explain_terms("\n".join(L))
    if ur:
        ur_block = ["", "🇵🇰 اردو میں", *ur["now"], *ur["plain"], *[f"• {x}" for x in ur["mean"]], UR_PAGE_NOTE]
        # keep the Urdu block ABOVE the optional details so it is never the part that gets cut
        marker = "──── 📋 DETAILS (optional) ────"
        a, sep, b = en.partition(marker)
        en = a.rstrip("\n") + "\n" + "\n".join(ur_block) + "\n\n" + sep + b
    return fit_telegram(en)


def report_structure(coin, tf, df):
    d = prep(df)
    if len(d) < 30:
        return f"Not enough {tf} candles for {coin} (need 30+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    plain, mean = plain_structure(st, price)
    plain_u, mean_u = plain_structure(st, price, "ur")
    return _wrap(_head("📐 MARKET STRUCTURE", coin, tf, price), plain, structure_lines(st, price), mean,
                 "HH/HL = buyers winning, LH/LL = sellers winning. BOS = trend continues; CHoCH = first break against it (early warning).",
                 st=st, price=price, pools=liquidity_pools(d),
                 ur=dict(now=market_now(st, price, lang="ur"), plain=plain_u, mean=mean_u))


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
    plain, mean = plain_liquidity(price, pools, br, hunts)
    plain_u, mean_u = plain_liquidity(price, pools, br, hunts, "ur")
    return _wrap(_head("💧 LIQUIDITY MAP", coin, tf, price), plain, liquidity_lines(price, pools, br, hunts, ind), mean,
                 "Sweep = wick through + close back inside (stops grabbed). Genuine breakout = close beyond that HOLDS on volume.",
                 st=st, price=price, pools=pools,
                 ur=dict(now=market_now(st, price, lang="ur"), plain=plain_u, mean=mean_u))


def report_smc(coin, tf, df, mtf=None, combo=None, cvd=None):
    """Smart-money zones: describes where big orders sat. No trade call here - that is the Sheet's job."""
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    st = structure_state(d)
    price = float(d["close"].iloc[-1])
    pools = liquidity_pools(d)
    br = classify_breaks(d, pools)
    obs, fvgs, pdi = order_blocks(d, st), fair_value_gaps(d), premium_discount(d, st)
    conf = smc_confluence(price, st, pools, br, obs, fvgs, pdi)
    reg = market_regime(d, st)
    plain, mean = plain_smc(price, pdi, conf)
    plain_u, mean_u = plain_smc(price, pdi, conf, "ur")
    zones = []
    live = sorted([o for o in obs if o["status"] != "broken"], key=lambda o: abs(price - o["mid"]))[:2]
    for o in live:
        zones.append(f"A {o['side']} order block sits at {fmt_p(o['bottom'])} - {fmt_p(o['top'])} "
                     f"({(o['mid'] - price) / price * 100:+.1f}% from price): big orders were placed there before.")
    for f in sorted([f for f in fvgs if f["status"] != "filled"], key=lambda f: abs(price - f["mid"]))[:1]:
        zones.append(f"A {f['side']} fair value gap sits at {fmt_p(f['bottom'])} - {fmt_p(f['top'])} "
                     f"({(f['mid'] - price) / price * 100:+.1f}% from price): price often comes back to fill such gaps.")
    mean = list(mean) + zones
    return _wrap(_head("🧱 SMART-MONEY ZONES", coin, tf, price), plain, smc_lines(price, obs, fvgs, pdi, conf), mean,
                 "Order block = last opposite candle before a structure break. FVG = 3-candle imbalance. OTE = 62-79% pullback of the last leg.",
                 st=st, price=price, pools=pools,
                 ur=dict(now=market_now(st, price, reg, lang="ur"), plain=plain_u, mean=mean_u))


def report_flow(coin, tf, df, taker_buy=None, book=None, taker_fee=0.001, maker_fee=0.0008, sizes=(1000, 10000, 100000)):
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    price = float(d["close"].iloc[-1])
    tb = taker_buy if (taker_buy is not None and len(taker_buy) == len(d)) else None
    cvd = cvd_analysis(d, tb)
    vp = volume_profile(d)
    ae = absorption_exhaustion(d, tb)
    bm, fills, L_cost = None, [], None
    if book and book.get("bids") and book.get("asks"):
        bm = book_metrics(book["bids"], book["asks"])
        for usd in sizes:
            fills.append((f"BUY ${usd:,.0f}", market_order_fill(book["asks"], usd, "buy", bm["mid"])))
        mid_size = sizes[min(1, len(sizes) - 1)]
        f = market_order_fill(book["asks"], mid_size, "buy", bm["mid"])
        L_cost = order_cost(mid_size, taker_fee, maker_fee, f["slippage_bps"] if f else 0.0)
    body = flow_lines(cvd, vp, ae, bm, fills, price)
    st = structure_state(d)
    if L_cost:
        body.append(f"Market vs limit on ${sizes[min(1, len(sizes) - 1)]:,.0f}: market order costs about ${L_cost['market_cost']:,.2f} "
                    f"(taker fee + slippage), a limit order at the touch ≈ ${L_cost['limit_cost']:,.2f} (maker fee) - "
                    f"saves ${L_cost['saving']:,.2f} but only if it gets filled.")
    plain, mean = plain_flow(cvd, vp, ae, bm)
    plain_u, mean_u = plain_flow(cvd, vp, ae, bm, "ur")
    return _wrap(_head("🌊 ORDER FLOW", coin, tf, price), plain, body, mean,
                 "CVD = who is hitting the market (aggressive). POC = the fair-price magnet. Price moves fast through low-volume nodes.",
                 st=st, price=price, pools=liquidity_pools(d),
                 ur=dict(now=market_now(st, price, lang="ur"), plain=plain_u, mean=mean_u))


def report_perp(coin, price_hist, oi_hist, funding, ls, liq_long=None, liq_short=None, window_label="24h"):
    """price_hist / oi_hist: chronological lists covering the same window (e.g. last 24 hourly values)."""
    price = price_hist[-1] if price_hist else None
    pc = pct_chg(price_hist[-1], price_hist[0]) if len(price_hist) >= 2 else None
    oc = pct_chg(oi_hist[-1], oi_hist[0]) if len(oi_hist) >= 2 else None
    cascade = liquidation_cascade(price_hist, oi_hist, liq_long, liq_short) if len(price_hist) >= 3 and len(oi_hist) >= 3 else None
    combo = combine_derivs(pc, oc, funding, ls, cascade)
    head = _head("📈 PERPETUAL FUTURES", coin, "", price) if price else [f"📈 PERPETUAL FUTURES - {coin}", "━━━━━━━━━━━━━━━━━━━━", ""]
    body = perp_lines(pc if pc is not None else 0.0, oc, funding, ls, cascade, combo,
                      oi_usd=oi_hist[-1] if oi_hist else None, window_label=window_label)
    plain, mean = plain_perp(combo, funding, pc, oc)
    plain_u, mean_u = plain_perp(combo, funding, pc, oc, "ur")
    return _wrap(head, plain, body, mean,
                 "Price + open interest = is NEW money entering? Funding = how crowded one side is. Crowded + a sharp move = liquidation cascade.",
                 ur=dict(now=[], plain=plain_u, mean=mean_u))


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
    body = mtf_lines(m)
    body += ["", f"Regime ({main_tf}): {reg['name']} (ADX {reg['adx']:.0f}, ATR percentile {reg['atr_pctile']:.0f}, "
                 f"squeeze percentile {reg['bb_width_pctile']:.0f})",
             f"Volatility: ATR {fmt_p(at['atr'])} = {at['atr_pct']:.2f}% of price ({at['label']}, {at['percentile']:.0f}th percentile)",
             f"ATR stops: 1× {fmt_p(at['stops'][1.0][0])} | 1.5× {fmt_p(at['stops'][1.5][0])} | 2× {fmt_p(at['stops'][2.0][0])} (longs; mirror for shorts)"]
    pdi = premium_discount(main, st)
    if pdi:
        fb = fib_levels(pdi["high"], pdi["low"], pdi["leg"])
        body += ["", f"Fibonacci of the {pdi['leg']}-leg {fmt_p(pdi['low'])} → {fmt_p(pdi['high'])}:",
                 "Retracements: " + " | ".join(f"{k:g}: {fmt_p(v)}" for k, v in fb["retracements"].items() if k in (0.382, 0.5, 0.618, 0.786)),
                 "Extensions:   " + " | ".join(f"{k:g}: {fmt_p(v)}" for k, v in fb["extensions"].items() if k in (1.272, 1.618, 2.0))]
    vw = vwap_set(main, st)
    if vw:
        body += ["", "Anchored VWAP (fair price of everyone who bought/sold since the anchor):"]
        for name, v in vw.items():
            body.append(f"• from {name}: {fmt_p(v['vwap'])} (band {fmt_p(v['lower'])} - {fmt_p(v['upper'])}) - price {v['price_vs']} by {abs(v['dist_pct']):.2f}%")
    plain, mean = plain_mtf(m, reg)
    plain_u, mean_u = plain_mtf(m, reg, "ur")
    return _wrap(_head("🧭 MULTI-TIMEFRAME + CONTEXT", coin, "", price), plain, body, mean,
                 "Higher timeframes set the bias; lower ones give the entry. ATR = normal candle size (use it for stops).",
                 st=st, price=price, pools=liquidity_pools(main),
                 ur=dict(now=market_now(st, price, reg, lang="ur"), plain=plain_u, mean=mean_u))


def report_pro(coin, tf, df, dfs=None, perp=None, taker_buy=None, book=None, perp_data=None, verdict=None, fmt_time=None):
    """The ONLY page that gives the buy / sell / wait verdict. Pass `verdict` (from merge_verdict) so it is the
    same one every other surface shows; without it a structure-only verdict is built from the candles."""
    d = prep(df)
    if len(d) < 40:
        return f"Not enough {tf} candles for {coin} (need 40+)."
    good = {k: v for k, v in (dfs or {}).items() if v is not None and len(v) >= 30}
    view = structure_view(d, good)
    st, price, pdi, pools = view["st"], view["price"], view["pdi"], view["pools"]
    v = verdict or verdict_from_structure(view, tf, coin)
    tb = taker_buy if (taker_buy is not None and len(taker_buy) == len(d)) else None
    cvd = cvd_analysis(d, tb)
    reg, at = view["reg"], view["at"]
    perp_line = perp
    if perp_data and (perp_data.get("funding") is not None or perp_data.get("oi")):
        ph, oh = perp_data.get("price") or [], perp_data.get("oi") or []
        pc = pct_chg(ph[-1], ph[0]) if len(ph) >= 2 else None
        oc = pct_chg(oh[-1], oh[0]) if len(oh) >= 2 else None
        casc = liquidation_cascade(ph, oh) if len(ph) >= 3 and len(oh) >= 3 else None
        combo = combine_derivs(pc, oc, perp_data.get("funding"), perp_data.get("ls"), casc)
        perp_line = plain_perp(combo, perp_data.get("funding"), pc, oc)[0][0]

    L = _head("🧠 PRO DATA SHEET", coin, tf, price)
    L += verdict_lines(v, fmt_time) + [""]
    L += ["📊 MARKET NOW"] + market_now(st, price, reg, view["mtf"])
    if v["action"] in ("BUY", "SELL") and v.get("plan"):
        L += [""] + next_lines(price, st, pools, v["plan"])
    else:
        L += [""] + next_lines(price, st, pools)

    sup, res = nearest_levels(price, st, pools)
    r = cvd["delta_ratio10"]
    L += ["", "──── 📋 QUICK FACTS ────",
          f"Floor (support): {fmt_p(sup) if sup is not None else 'none nearby'}",
          f"Ceiling (resistance): {fmt_p(res) if res is not None else 'none nearby'}"]
    if pdi:
        value = (f"broke {pdi['outside']} its recent range" if pdi.get("outside")
                 else "cheap side of its range" if pdi["zone"] == "DISCOUNT" else "expensive side of its range")
        L.append(f"Price value: {value}")
    L.append("Who is active: " + ("buyers" if r > 0.1 else "sellers" if r < -0.1 else "both about equal")
             + ("" if cvd["real"] else " (estimated)"))
    if perp_line:
        L.append("Futures: " + perp_line)
    L.append(f"Typical candle size (ATR): {at['atr_pct']:.2f}% of price")
    en = explain_terms("\n".join(L))
    ur = ["", "🇵🇰 اردو میں", *verdict_lines(v, fmt_time, "ur"), *market_now(st, price, reg, view["mtf"], "ur")]
    out = en + "\n" + "\n".join(ur) + "\n\nMore detail: tap the buttons below.\n" + DISCLAIMER
    return fit_telegram(out)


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
