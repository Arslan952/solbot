"""Tests for the one-final-verdict work: news negation, verdict merge, Pro pages, ideas, stories, menu, gate."""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402
import smc  # noqa: E402
from test_cards import make_df, patch_market, STEP_MS  # noqa: E402


# ---------- 8. news: "fails to rally" is not good news ----------
def test_news_negation():
    imp = lambda t: bot.news_impact({"title": t, "description": ""})[1]
    assert imp("Bitcoin fails to rally above $100K") == "BEARISH"
    assert imp("ETF approval delayed again") == "BEARISH"
    assert imp("Bitcoin rally stalls near resistance") == "BEARISH"
    assert imp("Bitcoin rallied after Fed cuts rates") == "BULLISH"
    assert imp("No evidence of a hack, exchange says") != "BEARISH"


def test_catalyst_negation():
    assert bot.catalyst_tags([{"title": "Binance lists XYZ"}])[0] == ["exchange listing"]
    real, neg = bot.catalyst_tags([{"title": "Binance listing delayed for XYZ"}])
    assert real == [] and neg == ["exchange listing"]
    assert bot.card_news_read([{"title": "Binance listing delayed for XYZ"}])["pts"] < 0
    assert bot.card_news_read([{"title": "Protocol denies hack rumors"}])["blocked"] is False


# ---------- 6 / 7. the verdict ----------
def _card(action, **kw):
    return dict({"action": action, "blockers": [], "needs": [], "pro": ["p1"], "con": ["c1"], "confidence": 60,
                 "score": 50, "plan": {"dir": 1, "entry": 100, "stop": 98, "tp1": 103, "tp2": 105, "rr1": 1.5, "rr2": 2.5, "stop_pct": 2}}, **kw)


def _view(side, agreement=70):
    return {"side": side, "agreement": agreement, "wd": {"why": ["w"], "cautions": [], "wait_for": ["x"], "side": None, "plan": None}}


def test_verdict_needs_both_engines():
    t0 = 1_000_000.0
    v = smc.merge_verdict(_card("BUY"), _view("BUY"), "1h", now=t0)
    assert v["action"] == "BUY" and v["agreement"] == 65 and v["plan"]["dir"] == 1
    assert smc.merge_verdict(_card("BUY"), _view("SELL"), "1h", now=t0)["action"] == "WAIT"
    assert smc.merge_verdict(_card("BUY"), _view(None), "1h", now=t0)["action"] == "WAIT"
    assert smc.merge_verdict(_card("WAIT"), _view("BUY"), "1h", now=t0)["action"] == "WAIT"
    nt = smc.merge_verdict(_card("NO TRADE", blockers=["thin"]), _view("BUY"), "1h", now=t0)
    assert nt["action"] == "NO TRADE" and nt["plan"] is None


def test_verdict_valid_until_and_event_cap():
    t0 = 3_600 * 1000 + 100                      # 100 s into an hour
    v = smc.merge_verdict(_card("BUY"), _view("BUY"), "1h", now=t0)
    assert v["valid_until"] == 3_600 * 1001 + 3 * 3600 and v["tf"] == "1h"
    v = smc.merge_verdict(_card("BUY"), _view("BUY"), "1h", now=t0, event=("CPI", 30))
    assert v["valid_until"] == t0 + 1800
    assert "valid until" in smc.verdict_headline(v).lower()


def test_agreement_wording():
    v = smc.merge_verdict(_card("BUY"), _view("BUY"), "1h", now=time.time())
    txt = "\n".join(smc.verdict_lines(v))
    assert "Signal agreement" in txt and "NOT the chance of winning" in txt and "onfidence" not in txt


def test_card_and_sheet_share_one_verdict(monkeypatch):
    patch_market(monkeypatch, drift=0.0008, seed=15)
    state = bot.default_state()
    monkeypatch.setattr(bot, "pro_candles", lambda coin, tf, limit=300, ttl=60: (make_df(tf, 0.0008, seed=15).iloc[:-1], None))
    monkeypatch.setattr(bot, "get_perp_bundle", lambda coin: {"funding": None, "ls": None, "oi": [], "price": []})
    html, r = bot.build_coin_card(state, "SOL", "1h")
    sheet = bot.build_pro_report("pro", "SOL", "1h", state)
    assert f"FINAL VERDICT: {'🟢' if r['action'] == 'BUY' else '🟡'} {r['action']}" in sheet
    assert "Valid until" in sheet and "valid until" in html.lower()
    assert "اردو" in sheet                                     # Urdu block
    assert len(sheet) < 4096
    if r["action"] in ("BUY", "SELL"):
        assert len(bot.pro_cfg(state)["signals"]) == 1          # the Sheet idea is saved for tracking


def test_other_pro_pages_never_give_a_call(monkeypatch):
    df = make_df("1h", 0.0008, seed=15).iloc[:-1]
    dfs = {t: make_df(t, 0.0008, seed=15).iloc[:-1] for t in ("15m", "1h", "4h", "1d")}
    pages = [smc.report_structure("SOL", "1h", df), smc.report_liquidity("SOL", "1h", df), smc.report_smc("SOL", "1h", df),
             smc.report_flow("SOL", "1h", df), smc.report_perp("SOL", [100, 101, 102, 103], [10, 11, 12, 13], 0.0004, 1.2),
             smc.report_mtf("SOL", dfs)]
    bad = re.compile(r"\b(BUY|SELL|WAIT|LONG|SHORT|ENTER)\b|WHAT YOU SHOULD DO|DO NOT")
    for p in pages:
        assert not bad.search(p), bad.search(p).group(0)
        assert "اردو" in p and "WHAT THIS MEANS" in p and len(p) < 4096


def test_jargon_is_explained_once():
    out = smc.explain_terms("CVD is up. CVD again. The CHoCH came, OTE zone.")
    assert out.count("net buying minus selling") == 1 and "first break against the trend" in out and "62-79%" in out


# ---------- gate on the live trade ----------
def test_trade_plan_follows_the_verdict():
    tech = {"15m": {"trend": "BULLISH", "volume_ratio": 2}, "1h": {"trend": "BULLISH", "rsi": 55, "adx": 30, "volume_ratio": 2},
            "4h": {"trend": "BULLISH"}}
    bias = {"score": 3.0, "bias": "BULLISH", "confidence": 80, "reasons": []}
    lv = bot.scenario_levels(tech, 67000)
    assert bot.build_trade_plan(bias, tech, lv, [])["action"] == "LONG"
    assert bot.build_trade_plan(bias, tech, lv, [], verdict={"action": "BUY", "tf": "1h"})["action"] == "LONG"
    p = bot.build_trade_plan(bias, tech, lv, [], verdict={"action": "WAIT", "tf": "1h"})
    assert p["action"] == "WAIT" and any("final verdict" in w for w in p["why"])
    assert bot.build_trade_plan(bias, tech, lv, [], verdict={"action": "UNKNOWN"})["action"] == "WAIT"


# ---------- 9 / 13. ideas and stories ----------
def test_pro_idea_is_tracked_and_explained():
    state = bot.default_state()
    v = smc.merge_verdict(_card("BUY"), _view("BUY"), "1h", now=time.time(), coin="SOL")
    sg = bot.log_pro_idea(state, v)
    assert sg and bot.log_pro_idea(state, v) is None
    rows = [(sg["seen"] + 1000, 101.0, 97.0)]                 # stop hit
    bot.advance_card_signal(sg, rows)
    assert sg["closed"] and sg["outcome"] == "stop"
    txt = bot.card_signal_update_text(sg)
    assert "What happened" in txt and "Why we gave it" in txt and "Pro idea" in txt
    assert "1 ideas" in bot.pro_ideas_text(state)


def test_story_variants():
    assert "never really worked" in " ".join(bot.story_lines("stop", -1, 0.1, -1, 3600))
    assert "reversed" in " ".join(bot.story_lines("stop", -1, 1.4, -1, 3600))
    assert "both targets" in " ".join(bot.story_lines("tp2", 2, 2, -0.2, 7200))
    t = bot.new_trade({"action": "LONG", "entry": 100.0, "stop": 98.0, "tp1": 103.0, "tp2": 105.0, "risk": 2.0, "rr1": 1.5, "rr2": 2.5}, 1000.0)
    bot.advance_trade(t, 101, 99, 1100)
    ev = bot.advance_trade(t, 100.5, 97, 1200)
    assert ev[-1][0] == "STOP" and "What happened" in bot.trade_event_text(t, "STOP", 98.0, {})


# ---------- 10. menu ----------
def test_menu_has_three_buttons_and_every_old_feature_is_reachable(monkeypatch):
    assert bot.MENU_ROWS == [["🟢 Now", "🔍 Why", "📚 Learn"]]
    keys = {k for _, items in bot.SUBMENUS.values() for _, k in items}
    for k in ("report", "scan", "brief", "movers", "my trade", "analyze coin", "pro data", "dump risk", "scoreboard",
              "stats", "plan", "glossary", "risk tools", "help", "health", "settings", "ideas"):
        assert k in keys and k in bot.MENU_ACTIONS
    sent = []
    monkeypatch.setattr(bot, "tg_send", lambda text, mk=None, *a, **k: sent.append((text, mk)))
    bot.handle_text(bot.default_state(), "🔍 Why")
    assert "WHY" in sent[-1][0] and sent[-1][1]["inline_keyboard"]
