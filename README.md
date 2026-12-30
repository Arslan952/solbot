# BTC Market Intelligence Bot (v3.9)

A Telegram bot that watches Bitcoin and the wider crypto market, explains what is happening in plain
English, finds coins with technical + news setups, and sends LONG / SHORT / WAIT setups with a public track record.
**It never places orders. Information only. Nobody can reliably predict pumps - it shows evidence and keeps score.**

## Top 20, 2-month spot outlook (`/top20`)
Ranks up to 80 liquid USDT coins on daily trend, strength vs BTC, volume, RSI, 14 days of headlines and a short event list
(`EVENTS` in `outlook.py`, update it by hand). Each coin shows price now, up / sideways / down ranges for 60 days, an exit level,
reasons and risks. The ranges come from volatility: they are **not predictions**, and the score is not a win chance.
This ranking has not been backtested.
Only Binance spot coins are listed. `/top20` asks your budget in USDT (or use `/top20 500`) and shows how much per coin;
if BTC trend is weak only half is used (otherwise 80%), at most 5 coins, max 30% of that money in one coin.

## New in v3.9 - PRO DATA (works for any coin and timeframe)
The maths lives in `smc.py` (keep it next to `bot.py`; it is shared with the news bot). Every command answers with live data
and has buttons to jump to the other modules / timeframes (the same message is edited in place).
- `/structure` - swing sequence **HH / HL / LH / LL**, **BOS vs CHoCH**, the protected level whose break would flip the trend.
- `/liquidity` - **buy-side / sell-side liquidity** (equal highs / lows), **sweeps vs genuine breakouts vs fake breakouts**,
  **stop hunts** and **inducement** traps.
- `/smc` - **order blocks**, **fair value gaps** (unfilled / partial / filled), **premium vs discount**, **OTE (62-79%)**,
  and a 0-6 confluence score for long and short.
- `/flow` - **CVD** (real Binance taker volume, or estimated), **volume profile with POC / value area / HVN / LVN**,
  **absorption and exhaustion**, **order book** (spread, depth imbalance, walls), **market-order slippage** and
  market-vs-limit cost.
- `/perp` - **funding** (with the cost of holding a position), **open interest**, **long/short ratio**,
  **liquidation cascades / squeezes**, and a combined price + OI + funding verdict.
- `/mtf` - **multi-timeframe** alignment, **market regime** (trend / range / squeeze / volatile), **ATR** stops,
  **Fibonacci** retracements + extensions, **anchored VWAP**.
- `/pro` - one-screen sheet with the headline of all of the above **and the decision**.
- **Every report now ends with "WHAT TO DO NOW" and starts with "IN PLAIN WORDS".** The decision is built from the data:
  LOOK FOR LONGS / LOOK FOR SHORTS / SETUP IS LIVE / WEAK LEAN / WAIT, with signal agreement (not a win chance), the reasons in plain English,
  the buy/sell zone, stop loss, two targets (real liquidity levels first) with R:R, a ready `/size` command, what would
  change the call (for example "wait for a close above X"), and cautions (crowded positioning, volatile regime, wide stop).
  When the signals disagree it says WAIT and tells you exactly what to wait for.
- **Risk tools:** `/size` (position size), `/rr` (risk:reward + break-even win rate), `/expectancy`, `/drawdown`
  (+ recovery table), `/ruin` (risk of ruin simulation), `/leverage` (liquidation price, safest leverage).
  `/expectancy`, `/drawdown` and `/ruin` use your own closed trades when you give no numbers.
- Menu buttons: **🧠 Pro data** and **🧮 Risk tools**.
Honest limits: the order-flow CVD is only *real* where taker-volume data exists (Binance candles); otherwise it is estimated
and labelled so. Inducement and order-block detection are rule-based approximations of discretionary concepts - treat them as
prompts to look at the chart, not as signals.

## New in v3.8 - a cleaner, calmer chat
- **⚙️ Settings screen (`/settings`):** timezone, language, alert style, quiet hours, morning brief, digest, risk and
  pause/resume in ONE message. Every tap changes the setting and redraws the same message - nothing new is posted.
  The first-run setup (`/start`) uses the same screen.
- **Short analysis first:** `/analyze SOL 1h` now posts the chart plus an 8-line quick read (bias, trend, nearest levels,
  bull/bear triggers). Tap **📖 Full read** to expand the same message, **📉 Quick read** to shrink it again.
- **Live progress:** `/scan` shows a progress bar that updates in place and disappears when the result arrives.
  The "Analysing..." placeholder is also removed once the answer is ready.
- **Friendly errors:** failed analyses/scans say what to check and offer a **🔄 Try again** button.

## New in v3.7 - reliability, honesty and buttons
- **Button menu:** three permanent buttons - **🟢 Now** (what to do), **🔍 Why** (reasons and evidence), **📚 Learn** (words, risk
  tools, help, settings). Each opens the old features grouped by the question they answer. `/menu` shows it again.
- **Alerts fixed:** price alerts now look at candle highs/lows, so a quick wick through your level is no longer missed;
  candle-close alerts work for **any coin** (`/alert close SOL 1h above 200`) and check every candle that closed since the last check.
- **Honest scoreboard:** each pick gets a stop of about 1/3 of that coin's own 24h range (2-8%) and a target 1.67x the stop
  (not a flat -3%/+5% for every coin), fees/slippage are charged, finished picks are re-checked against real 5-minute candle
  highs/lows, and `/scanstats` tells you whether higher scores really do better (needs 20+ finished picks).
- **Built-in event calendar:** FOMC, CPI, PPI, PCE and the jobs report are built in (verified against the Fed/BLS/BEA sites), so
  the no-trade window still works when the free calendar feed is down. Update the lists in `bot.py` once a year.
- **Safer:** the bot token is hidden in logs, long messages can no longer be dropped, the state file has an automatic backup
  (a corrupt file no longer wipes your track record), Claude calls retry, validate the answer and have a daily limit,
  a weekly loss limit (`WEEKLY_LOSS_LIMIT`, default 6R) was added, and the crash counter resets after a stable hour.
- **Commands answer during a scan** instead of waiting ~1 minute.
- **Backtest any coin:** `python bot.py --backtest 180 SOL`.
- **Dump list** says which coins have futures (can be shorted) and which are spot-only.
- **Optional state branch (GitHub):** set repository variable `STATE_BRANCH_SYNC=1` to also save state to a git branch every
  10 minutes (see `DEPLOY.md`).

## New in v3.5 - Morning Brief
Every morning at your local time (default 07:30, set your timezone with `/tz`) the bot posts and **pins** one message:
- **🟢 Potential to go up** - top 5 coins where technical and news/positioning conditions line up, with why, a confirm
  level and an invalid level.
- **🔴 At risk of dumping** - top 5 coins with breakdown setups (support breaking, heavy selling volume, weak vs BTC,
  falling EMAs, crowded longs, negative news such as unlocks/hacks/delistings), plus an **overheated after a big pump**
  list. Coins that are already deeply oversold are labelled "bounce risk" instead of "high risk".
- BTC mood, today's big events, and **how yesterday's two lists actually did 24h later** (the running record is in `/scanstats`).
- Commands: `/brief` (now), `/dump` (dump-risk list now), `/morning 07:30`, `/morning off`. Or just ask:
  "morning brief", "which coins will dump?", "which coins will pump or dump today?".
- It is a watch-list of conditions, not a prediction: confirm with a candle close, use a stop, keep size small on small coins.

## New in v3.4
- **Chart analysis for any coin and timeframe:** `/analyze SOL 15m` (5m 15m 30m 1h 4h 1d 1w) or just type
  "analyze DOGE on 4h". You get a chart image (candles, EMAs, VWAP, support/resistance zones, swings, volume,
  RSI, scenario lines) plus a written read: trend + strength, higher-timeframe agreement, levels, Fibonacci
  zones, squeeze, divergence, candle patterns, breakout with/without volume, and bullish/bearish scenarios with
  triggers, targets and "wrong if" levels. Timeframe buttons under every analysis.
- **Breakout scanner:** `/scan` or ask "which coin may break out?". Every 15 minutes it scores ~50 liquid coins:
  squeeze release, pressing resistance, volume build-up, strength vs BTC, EMA alignment, higher lows, ADX waking up,
  healthy RSI, 4h trend, open interest rising while price is flat, funding, and news catalysts (listings,
  partnerships, upgrades) - minus penalties (already pumped, overheated, crowded longs, unlock/hack/delisting).
  The best idea is **pinned with its chart**, with "why technically", "why news-wise", confirm/invalid levels and
  risk flags. It is unpinned automatically when invalidated, replaced by a stronger setup, or after 24h.
  An "overheated - pullback risk" list shows coins likely to dump.
- **Scoreboard (`/scanstats`):** every pick is paper-traded (stop and target scaled to the coin's own volatility, 24h, after
  fees) and compared with BTC, so you can see whether the scanner has any edge. Judge it after 100+ picks.
- **Listing monitor**, **"approaching resistance/support"** alerts (BTC + watchlist) and **`/digest on 3`** to bundle
  routine alerts into one message.
- Always-on server option: see `DEPLOY.md` (Docker / systemd).

## Everything else
- **Ask it things:** "why did SOL pump today?" (`/why`), `/coin`, `/movers`, "weekend outlook" (`/weekend`),
  any market question (needs `ANTHROPIC_API_KEY`, answered from live data, never "buy now").
- **Pinned messages:** live trade (self-updating), NO-TRADE WINDOW before big news, daily plan, weekend outlook,
  data-problem alerts, Breakout Watch. Critical alerts always make a sound; `/quiet` and `/mode important` silence the rest.
- **Trade alerts** with limit entry, stop, TP1/TP2, size and required leverage (capped), buttons
  (Why this signal · Chase check · I took it · I skipped), daily loss limit, max trades per day, weekend mode.
- Price alerts (`/alert 70000`, `/alert SOL 200`, `/alert close 1h above 68000`), watchlist, timezone, language
  (`/lang ur`), onboarding (`/start`), daily and weekly recaps, `/export`, `/health`.

## Setup
1. Create a bot with @BotFather; send it a message to get your chat id.
2. GitHub → Settings → Secrets and variables → Actions: `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` (optional `ANTHROPIC_API_KEY`).
3. Actions → *BTC Market Bot* → Run workflow (then hourly, queued back-to-back), **or** run it on a server (`DEPLOY.md`).
4. In Telegram send `/start` and tap your timezone, risk, language and alert style.

## Commands
`/menu /settings /structure /liquidity /smc /flow /perp /mtf /pro /size /rr /expectancy /drawdown /ruin /leverage /scan /analyze /scanstats /report /brief /dump /morning /why /coin /movers /weekend /plan /watch /unwatch /alert /digest`
`/coins /card /cards /cardstats /follow` (coin cards: BUY / SELL / WAIT with entry, stop, targets)
`/trade /stats /chart /details /glossary /account /risk /pause /resume /tz /quiet /mode /lang /status /health /export /weekly /start /help`

## Scalp record
- `/scalpstats` - live scalp alerts: successful (TP1 hit first), failed (stop hit), not filled, timed out, net R after fees.
- `/scalpstats test SOL 3` or `python bot.py --scalptest 7 SOL` - replay the same rules on past candles.
- Only alerts sent after this update are tracked.


`python bot.py --backtest 180` (or `--backtest 180 SOL`) or Actions → Backtest (choose days and coin).
`pip install -r requirements-dev.txt && pytest -q` - the tests never use the real internet.
The backtest covers the technical rules only; live signals also use news/futures data and wait for several confirmations.

## Honest limits
- The scanner finds *conditions that often precede* bigger moves. Most hours it finds nothing clean, and many picks fail -
  that is what the scoreboard is for. Small coins can be manipulated: use small size and a stop.
- News is read from headlines (Google News) - it can lag, be rumor-based, or miss a story. The bot says "no catalyst found" instead of inventing one.
- The scanner uses ~100 API calls per run; free sources can rate-limit or be blocked from GitHub's US servers (`/health`).
- On GitHub Actions the scan runs only while a session is active; a server is smoother. Commands are answered during a scan.
- Pinning works in a private chat; in a group the bot must be admin. Spot ETF flows and whale/social data are not included (no free reliable API).


## One final verdict (v4)
- Reports, chart analysis, coin cards and the 🧠 Sheet all show the SAME verdict from `get_verdict()` (bot.py) / `merge_verdict()` (smc.py).
- BUY / SELL only when the indicator engine and the chart-structure engine agree; safety blockers (thin volume, wide spread, news, big event) give NO TRADE; everything else is WAIT.
- Every verdict shows its timeframe and a "valid until" time (a few candles after the next close; shortened before a big event).
- "Signal agreement" (0-100 and bars) says how strongly the checks agree. It is NOT a chance of winning.
- The other Pro Data pages (/structure /liquidity /smc /flow /perp /mtf) only explain the chart, in simple English and Urdu, with jargon explained where it appears.
- The live BTC/focus-coin trade alert is gated by the verdict. The backtest (`--backtest`) does not use the verdict, because history for news, spread and volume is not available.
- Every BUY/SELL on the Sheet is saved and followed (`/ideas`); every finished signal or trade gets a "what happened and why" note.
- Headline reading understands negation ("fails to rally", "approval delayed" are not good news).
