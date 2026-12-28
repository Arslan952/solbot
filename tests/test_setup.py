"""Tests for the liquidity sweep + BOS + fair value gap setup and /setup."""
import pandas as pd

import bot
import smc
from test_features import Sink


def candles(mirror=False, extra=()):
    rows = [(100, 101, 99, 100)] * 40
    rows += [(100, 101, 98, 99), (99, 100, 97, 98), (98, 99, 95, 97),        # swing low 95
             (97, 100, 97, 99), (99, 102, 98, 101), (101, 104, 100, 102),    # swing high 104
             (102, 103, 100, 101), (101, 102, 99, 100), (100, 101, 98, 99),
             (99, 100, 94, 98),                                              # sweep of 95
             (98, 100, 97, 99.5), (100, 106, 99.8, 105.5),                   # displacement, close > 104
             (105.5, 107, 103, 106)]                                         # gap 100 - 103
    rows += list(extra)
    if mirror:
        rows = [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in rows]
    return pd.DataFrame([(i * 900000, o, h, l, c, 100) for i, (o, h, l, c) in enumerate(rows)], columns=smc.COLS)


def test_long_setup_and_short_mirror():
    x = smc.find_setups(candles())[0]
    assert (x["side"], x["status"]) == ("LONG", "WAITING")
    assert (x["level"], x["gap_bottom"], x["gap_top"], x["entry"]) == (95, 100, 103, 101.5)
    assert x["stop"] < 94 < x["entry"] < x["tp1"] < x["tp2"]
    y = smc.find_setups(candles(mirror=True))[0]
    assert y["side"] == "SHORT" and y["stop"] > y["entry"] > y["tp1"] > y["tp2"]


def test_status_after_entry_and_stop():
    assert smc.find_setups(candles(extra=[(106, 106, 101, 102)]))[0]["status"] == "ACTIVE"
    assert smc.find_setups(candles(extra=[(106, 106, 101, 102), (102, 102, 90, 91)]))[0]["status"] == "STOPPED"


def test_flat_market_has_no_setup():
    assert smc.find_setups(candles().iloc[:40].reindex(range(60), method="ffill")) == []


def test_alert_sent_once_and_manual_check(monkeypatch):
    sink = Sink()
    monkeypatch.setattr(bot, "pro_candles", lambda coin, tf, limit=300, ttl=60: (candles(), None))
    state = bot.default_state()
    state["setups"]["tfs"] = ["15m"]
    monkeypatch.setattr(bot, "setup_coins", lambda s: ["SOL"])
    bot.check_setups(state)
    bot.check_setups(state)
    assert len(sink.sent) == 1 and "NEW TRADE SETUP" in sink.texts
    bot.handle_command(state, "/setup", ["SOL", "15m"])
    assert "LONG SETUP - SOL/USDT 15m" in sink.sent[-1]["text"]
    bot.handle_command(state, "/setup", ["off"])
    state["setups"]["seen"] = []
    n = len(sink.sent)
    bot.check_setups(state)
    assert len(sink.sent) == n


def test_scalp_signal_sent_once_with_1r_2r(monkeypatch):
    sink = Sink()
    monkeypatch.setattr(bot, "pro_candles", lambda coin, tf, limit=300, ttl=60: (candles(), None))
    monkeypatch.setattr(bot, "setup_coins", lambda s: ["SOL"])
    x = smc.find_setups(candles(), scalp=True)[0]
    risk = x["entry"] - x["stop"]
    assert (x["tp1"], x["tp2"]) == (x["entry"] + risk, x["entry"] + 2 * risk)
    state = bot.default_state()
    bot.check_scalps(state)
    state["setups"]["scalp_bucket"] = None
    bot.check_scalps(state)
    assert len(sink.sent) == 1 and "SCALP BUY" in sink.texts
    bot.handle_command(state, "/scalp", ["off"])
    state["setups"].update(seen=[], scalp_bucket=None)
    n = len(sink.sent)
    bot.check_scalps(state)
    assert len(sink.sent) == n
