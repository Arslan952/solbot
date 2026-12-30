"""Tests for the scalp win / loss record."""
import bot
import smc
from test_features import Sink
from test_setup import candles

STEP = 300000


def five(extra=()):
    d = candles(extra=extra)
    d["time"] = d["time"] // 3          # 15m spacing -> 5m spacing
    return d


def rec_and_levels():
    d = five()
    x = smc.find_setups(d, scalp=True)[0]
    return bot.scalp_record("SOL", x, d), x


def outcome(*extra):
    rec, _ = rec_and_levels()
    out = bot.scalp_outcome(five(extra), rec)
    return out and out[0]


def test_win_loss_open_and_not_filled():
    _, x = rec_and_levels()
    e, s, t = x["entry"], x["stop"], x["tp1"]
    fill = (e + 1, e + 1, e - 0.1, e)
    assert outcome(fill) is None
    assert outcome(fill, (e, t + 0.1, e - 0.1, t)) == "WIN"
    assert outcome(fill, (e, e, s - 0.1, s)) == "LOSS"
    assert outcome(fill, (e, t + 0.1, s - 0.1, e)) == "LOSS"            # both in one candle
    assert outcome(*[(e + 1, e + 2, e + 0.5, e + 1)] * 6, fill) == "NOT_FILLED"
    assert outcome(fill, *[(e, e + 0.1, e - 0.1, e)] * 48) == "TIMEOUT"


def test_alert_is_recorded_and_scored(monkeypatch):
    sink = Sink()
    frame = {"df": five()}
    monkeypatch.setattr(bot, "pro_candles", lambda coin, tf, limit=300, ttl=60: (frame["df"], None))
    monkeypatch.setattr(bot, "setup_coins", lambda s: ["SOL"])
    state = bot.default_state()
    bot.check_scalps(state)
    assert [r["status"] for r in state["scalp_log"]] == ["OPEN"]
    r = state["scalp_log"][0]
    e, t = r["entry"], r["tp1"]
    frame["df"] = five([(e + 1, e + 1, e - 0.1, e), (e, t + 0.1, e - 0.1, t)])
    bot.handle_command(state, "/scalpstats", [])
    assert r["status"] == "WIN" and "Successful (TP1 hit): 1" in sink.texts


def test_replay_finds_the_same_signal():
    _, x = rec_and_levels()
    e, t = x["entry"], x["tp1"]
    d = five([(e + 1, e + 1, e - 0.1, e), (e, t + 0.1, e - 0.1, t), (t, t, t, t)])
    assert [r["status"] for r in bot.replay_scalps("SOL", d, window=len(five()))] == ["WIN"]
