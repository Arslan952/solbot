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
    monkeypatch.setattr(bot, "binance_tickers", lambda: tk)
    monkeypatch.setattr(bot, "get_klines", lambda *a, **k: candles(n=260, step=86400, sigma=2))
    monkeypatch.setattr(bot, "parse_rss", lambda *a: [])
    monkeypatch.setattr(bot, "tg_send", lambda msg, *a, **k: sent.append(msg))
    bot.handle_command({}, "/top20", ["500"])
    body = [s for s in sent if "TOP 20" in s or "score " in s]
    assert sum(s.count("score ") for s in body) == 20
    assert all(len(s) < 4096 for s in sent)


def test_free_text_routes_to_top20(monkeypatch):
    _reset()
    calls = []
    monkeypatch.setattr(bot, "cmd_top20", lambda s, a=None: calls.append(1))
    bot.handle_text({}, "tell me top 20 coin which will pump in upcoming two months")
    assert calls == [1]
    _reset()


def test_asks_budget_then_uses_the_reply(monkeypatch):
    _reset()
    got, state = [], {}
    monkeypatch.setattr(bot, "send", lambda *a, **k: True)
    bot.handle_command(state, "/top20", [])
    assert state["top20_wait"]
    monkeypatch.setattr(bot, "cmd_top20", lambda s, a=None: got.append(a))
    bot.handle_text(state, "200 USDT")
    assert got == [["200 USDT"]]
    _reset()


def test_allocation_stays_inside_budget():
    rows = [{"coin": f"C{i}", "score": 80, "sigma": 0.03, "price": 10.0, "verdict": "SPOT CANDIDATE",
             "levels": {"stop": 9.0}} for i in range(8)]
    btc = {"close": 90, "ema50": 100}
    plan, cash, _ = outlook.allocate(rows, 1000, btc)
    assert len(plan) == 5 and sum(x["usd"] for x in plan) <= 500 and cash >= 500
    for budget in (10, 25, 50, 200):                          # small budgets still get amounts
        plan, cash, _ = outlook.allocate(rows, budget, btc)
        assert plan and all(x["usd"] >= 10 for x in plan) and cash >= 0
    weak = [dict(r, verdict="WATCH ONLY") for r in rows]
    plan, cash, passed = outlook.allocate(weak, 200, btc)
    assert plan and not passed and cash >= 140


def test_binance_only_no_fallback(monkeypatch):
    _reset()
    urls = []
    monkeypatch.setattr(bot, "http_json", lambda url, *a, **k: urls.append(url))
    assert bot.binance_tickers() == {}
    assert urls and all("binance" in u for u in urls)
    _reset()
