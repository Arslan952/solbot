"""/top20: scoring, ranges, message sizes and routing. No real network."""
from datetime import date

import bot
import outlook
from test_scanner import candles, _reset


def test_metrics_need_history_and_movement():
    assert outlook.metrics(candles(n=40, step=86400)) is None
    assert outlook.metrics(candles(n=260, step=86400, sigma=0.01)) is None


def test_ranges_are_ordered_and_events_expire():
    m = outlook.metrics(candles(n=260, step=86400, sigma=2, drift=0.1))
    lv = outlook.ranges(m["close"], m)
    assert lv["bear"] < lv["flat_low"] < m["close"] < lv["flat_high"] < lv["bull"]
    assert lv["stop"] < m["close"]
    before = outlook.score("ONDO", m, m, today=date(2026, 12, 23))[0]
    after = outlook.score("ONDO", m, m, today=date(2027, 2, 1))[0]
    assert before < after


def test_command_sends_20_coins_within_telegram_limit(monkeypatch):
    _reset()
    sent = []
    tk = {f"C{i}": {"price": 100.0, "quote_vol": 1e8 - i} for i in range(30)}
    monkeypatch.setattr(bot, "refresh_tickers", lambda: tk)
    monkeypatch.setattr(bot, "get_klines", lambda *a, **k: candles(n=260, step=86400, sigma=2))
    monkeypatch.setattr(bot, "parse_rss", lambda *a: [])
    monkeypatch.setattr(bot, "tg_send", lambda msg, *a, **k: sent.append(msg))
    bot.handle_command({}, "/top20", [])
    body = [s for s in sent if "TOP 20" in s or "score " in s]
    assert sum(s.count("score ") for s in body) == 20
    assert all(len(s) < 4096 for s in sent)


def test_free_text_routes_to_top20(monkeypatch):
    _reset()
    calls = []
    monkeypatch.setattr(bot, "cmd_top20", lambda s: calls.append(1))
    bot.handle_text({}, "tell me top 20 coin which will pump in upcoming two months")
    assert calls == [1]
    _reset()
