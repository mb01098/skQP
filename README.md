# QUANT PILOT

A seven-agent trading desk with a **daily trend** strategy for ten large coins and a 5-minute **Liquidity Sweep** strategy for **XAUUSD** and **BTCUSD**, with a 3D mission-control interface. It starts on the built-in paper account with real Binance prices. You need no broker and no API key. A synthetic market is still available under **Settings → Market data**.

> **Educational use only. Not financial advice. Trading involves risk of loss.** Nothing here promises profits. Backtests on synthetic or historical data do not predict future results.

---

## 3-command setup

```bash
python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt   # macOS/Linux: .venv/bin/python
npm --prefix frontend install
python run.py                                                                       # or: npm run start
```

`run.py` copies `.env.example` to `.env` on the first run (Demo Mode on), installs anything missing, then starts:

| Service  | URL |
|----------|-----|
| App      | http://localhost:5174 |
| API      | http://127.0.0.1:8766/api/health (WebSocket at `/ws`) |

Press `Ctrl+C` to stop both. To restart, run `python run.py` again.

**Quick start:** choose where to trade with the account button at the top (**Built-in paper** or a broker's paper account), then open **Strategy** to see what each symbol trades and **Broker** for connections and the trader log.

## Adding the Claude API key

1. Put your key in `.env`: `ANTHROPIC_API_KEY=sk-ant-...`. The model is set by `ANTHROPIC_MODEL` (default `claude-sonnet-5-5`).
2. Restart with `python run.py`. The banner switches to **Analyst: Claude**.

The Analyst receives the Hunter's candidate plus compact context and must return **strict JSON**, which is validated by Pydantic (`AnalystDecision`). On invalid JSON it retries once, then falls back to `NO_TRADE`. Claude can only **refine or reject**: entry and SL are pinned to the Hunter's numbers, and targets are clamped to the candidate's range. Rate limits, timeouts and network errors show a friendly toast, and that setup is scored by the rule-based Analyst instead. Without a key, the rule-based Analyst is used throughout.

## Real crypto prices (Binance, Coinbase, Kraken)

In **Settings → Mode → Market data**, choose an exchange. The desk then runs on BTC, ETH, BNB, XRP, SOL, TRX, HYPE, ZEC, DOGE and LINK with live public prices. No account or API key is needed for prices. The choice is remembered after a restart.

- Binance prices are in USDT. Coinbase does not list TRX. Kraken only publishes 2.5 days of 5M candles, so it cannot be used in the Backtest Lab.
- Every entry pays the live spread and every order pays the exchange fee. The defaults are lowest-tier market-order fees; set your own with `BINANCE_FEE_PCT`, `COINBASE_FEE_PCT` and `KRAKEN_FEE_PCT` in `.env`.
- Changing the market data closes open paper trades at their last price.
- Short trades and positions larger than the balance assume a margin or futures account. Funding and borrowing costs are not included.
- Coins trade the **daily trend** below. The 5-minute sweep strategy **lost money on all ten coins after fees** over 60 days of Binance prices (Oct-Dec 2026); you can still choose it per symbol in **Strategy → Edit**.

### Daily trend strategy (coins on exchange prices)
- **Buy** when a daily candle (00:00 UTC) closes above the highest price of the previous 20 days. Buy only. If the app was closed at that moment it still buys up to 12 hours later.
- **Sell** at a stop 3 average daily ranges below the price. It moves up at each daily close and never down. A close below the 20-day low also sells. There is no profit target.
- **Size:** 1% of the account at risk per trade, never more than the free cash, at most 6 coins at once (**Max open trend trades**).
- **Tests** (Binance prices, 0.1% fee, one $10,000 account, 6 coins at most): 2018-2026 made money overall, mostly in 2020-2021. It lost about 10% in 2022, and January 2025 to March 2026 was nearly flat (+2%). The worst drop was about 18%. The coins tested are today's largest, which flatters the past.
- Open trades and the balance are saved. After a restart, every 5M candle since then (up to 60 days) is applied, so missed stops are still handled. **While the app is closed, nothing is sold.**

### Choosing a strategy
| Id | What it does | Trades on |
|---|---|---|
| `trend` (default) | daily close above the 20-day high | built-in paper, broker paper accounts |
| `sweep` | 5-minute liquidity sweep | built-in paper, MT5 |
| `intraday_pullback` | 15-minute pullback in a 1-hour uptrend | its own simulated account only |

A coin trades exactly one strategy at a time, and signals are never combined. Changes apply from the next candle, without a restart; a trade that is already open keeps its own exits.
- **Per coin:** Strategy → Edit, or `PUT /api/symbols/BTCUSD` with `{"strategy": "intraday_pullback"}`.
- **All coins without their own choice:** `CRYPTO_STRATEGY` in `.env`, or `PUT /api/strategies/default` with `{"strategy": "..."}` while running (this wins over `.env`).
- `GET /api/strategies` lists all strategies, their settings and each plug-in's account.

### Intraday pullback (plug-in, simulated money only)
Buys only, with no borrowed money and never adding to a trade. It has no broker code and opens nothing while a broker account is selected.
1. **Trend (closed 1H candles):** EMA20 above EMA50, close above EMA50, EMA50 higher than 5 hours ago. Skipped as choppy when the averages are closer than 0.5 ATR or 24-hour efficiency (net move / total move) is below 0.25.
2. **Support:** the latest 1H swing high (highest of 3 candles on each side, up to 72 hours old) that a 1H candle has since closed above.
3. **Entry:** within 8 candles the price touched support (0.25 ATR), no 15M candle closed 0.5 ATR below it, and a rising 15M candle closes 0.1 ATR above it.
4. **Exit:** stop 0.25 ATR under the pullback low, target at the high since the breakout, or after 24 hours. If one 5M candle holds both stop and target, the stop counts. Gaps fill at the open.
5. **Limits:** 0.5% of the account at risk including costs, reward:risk of 1.5 after costs, 5 trades and a 2% loss per UTC day, 3 open trades. Costs: exchange fee, today's spread (at least 0.02%) and 0.05% slippage per order.

All of these are settings: `python -m backend.strategies list` explains them; change them with `PUT /api/strategies/intraday_pullback/options` and `{"options": {"min_rr": 2}}` (settings left out go back to their defaults). Trades, trader log and server log carry the id `intraday_pullback`.

```bash
.venv\Scripts\python -m backend.strategies backtest intraday_pullback --days 90                        # all coins, one shared account
.venv\Scripts\python -m backend.strategies backtest intraday_pullback --coins BTCUSD --set min_rr=2
```
Reports go to `backend/strategy_results/`. The Backtest Lab tests one coin. Results are hypothetical and not evidence of future profit.

**Coins:** `backend/strategies/universe.json` holds dated coin lists (or point `STRATEGY_UNIVERSE_FILE` at your own). A test uses the list that was valid at each moment. The supplied list is only today's ten, so reports warn about survivorship bias until you add historical lists and set `point_in_time` to true.

**Adding a strategy:** subclass `Strategy` in `backend/strategies/` (`prepare` and `signal`), then add it to `STRATEGIES` in `backend/strategies/__init__.py`. Selection, account, limits, logs and backtest come with it.

## Trading accounts and brokers

The account button at the top and the **Broker** page show every account, whether it is connected, and which one is in use. The **trader log** lists each connection, order and close.

| Account | Coins | Set up |
|---|---|---|
| **Built-in paper** | all 10 | nothing |
| **Binance Testnet** | all 10 | keys from <https://testnet.binance.vision> into `BINANCE_TESTNET_KEY` / `BINANCE_TESTNET_SECRET` |
| **Alpaca Paper** (US) | those Alpaca lists | paper keys into `ALPACA_PAPER_KEY` / `ALPACA_PAPER_SECRET` |
| **MetaTrader 5** | gold and Bitcoin, 5-minute strategy, if the broker offers them | see below |

- Binance and Alpaca orders can only go to their **test servers**; the addresses are fixed in the code, so real-money keys do not work. Restart after changing `.env`.
- The desk manages its own $10,000 on each account and books the broker's fill prices. Stops are watched by the app, not left at the broker.
- **Send $20 test order** buys and sells a little Bitcoin to prove the connection works.
- Close open broker trades before switching account or price source. Binance wipes test accounts about once a month.

## Switching from Demo to MetaTrader 5 (Windows only)

1. Install and open **MetaTrader 5**, then log in to your **demo** account.
2. Click **Algo Trading** in the MT5 toolbar so it turns green.
3. Fill in `.env`: `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`, `MT5_PATH` (for example `C:\Program Files\MetaTrader 5\terminal64.exe`). Then restart.
4. In **Settings → Mode**, choose **MT5 live data**, then **MT5 orders**. The pill changes to **MT5 DEMO**.
5. In **Settings → MT5 symbols**, confirm your broker's names (for example `XAUUSDm` or `GOLD`). Candidates are auto-detected.
6. Use **Send test order** (Settings or Signals). It places the minimum lot on the demo account and closes it, so it appears in MT5's Trade tab and then History.

The **MT5 status card** checks the bridge every 10 seconds: terminal connected, Algo Trading, account trade permission, the configured account actually logged in, and symbol availability. Every failure shows the exact fix. If MT5 drops, the desk falls back to the built-in paper account with Binance prices and says so.

**Order flow** (only after Guardian approval): build the request (volume normalized to min/step/max; fill mode FOK → IOC → RETURN), validate SL/TP against the stops and freeze levels, run `order_check`, then `order_send` (with one requote retry), then confirm the fill via `positions_get`. Every step is logged in the **MT5 Execution Log** with its retcode, ticket and fill price. Open positions are then managed: break-even at 1R, 50% partial close at TP1, and a trailing stop toward TP2. Positions and deals sync every 2 seconds, so manual changes in the terminal also appear in the app.

**Safety:** Orders are refused on non-DEMO accounts unless `.env` has `MT5_MODE=live` **and** you unlock Live in Settings by typing `I UNDERSTAND THE RISK`. Each `signal_id` can create at most one order, tracked in SQLite so it holds across restarts. The kill switch blocks new orders and can close every position carrying magic number `20260101`. LLM output never reaches `order_send` without passing AEGIS. The MT5 password is never logged or returned by the API.

On macOS and Linux, the MT5 Python package is unavailable. The app stays in Demo/Paper mode and shows a banner explaining why.

## Architecture

```
Scout → Cartographer → Hunter → Analyst (Claude) → Guardian (AEGIS) → Executioner → Chronicler
data    liquidity map   sweep    strict JSON        hard vetoes         paper | MT5   SQLite journal
```

Every agent implements `run(context) -> AgentResult(status, summary, data, confidence, timestamp)`. The Orchestrator runs them on each 5M close (Demo replays one candle every 3 seconds) and streams every result over the WebSocket.

```
backend/
  main.py               FastAPI REST + /ws
  config.py             .env settings (secrets never printed)
  agents/               base.py + one file per agent
  core/                 orchestrator, strategy, indicators, risk, paper_engine, mt5_client,
                        demo_data, exchange, brokers, trend, backtest, db, models, events
frontend/src/
  components/ scenes/ views/ store/ lib/
tests/                  strategy, risk, schema, MT5 bridge (mocked), optional MT5 integration
run.py                  one-command launcher
```

### Strategy rules (Hunter + AEGIS)
- **Levels:** PDH/PDL, Asian range high/low, 4H swing highs/lows, equal highs/lows (15M clusters).
- **Sweep:** the wick pierces the level by 10–25 pips (XAU) or 0.15–0.40% (crypto), coming from inside the range.
- **Volatility scaling (XAU, experimental, off by default):** set **XAU normal candle range** above 0 and sweep depths and the SL buffer widen by (average 5M range over the previous day) ÷ that value, never below 1×. A value of 0.85 did worse than fixed distances on held-out real gold data.
- **Displacement:** a close back inside within 3 candles, with a body ≥ 1.2× the 20-candle average (a volume spike counts as a bonus).
- **Entry / exits:** entry on the confirmation close; SL beyond the wick plus 5 pips (XAU) or 0.1% (crypto); TP1 at 1:2; TP2 at the next liquidity pool (≥ 1:3).
- **AEGIS vetoes:** spread, risk per trade (1% default, 2% maximum, automatic lot sizing), 4% daily drawdown kill, max open trades, RR ≥ 1:2, confidence ≥ 7, session filter (gold: London/NY), news-hour filter, duplicate/cooldown, kill switch.

### Shared and per-symbol settings
- **Settings → AEGIS guardrails** holds the settings shared by every symbol.
- The **Strategy** tab (top bar) shows what each symbol trades, switches a symbol on or off, gives it its own values, and tests it on 60 days of real prices with spread and fees. Values a symbol does not own follow the shared ones.
- Account limits (daily loss, open trades, max risk, news and session filters) are always shared.
- **Max trading cost** vetoes a trade when fees plus spread exceed that share of the money risked (`0.25` = a quarter, `0` = off).

## Tests

```bash
.venv\Scripts\python -m pytest -q           # unit tests: sweep detector, risk, JSON schema, mocked MT5 bridge
set QP_MT5_INTEGRATION=1 && .venv\Scripts\python -m pytest tests/test_mt5_integration.py   # places and closes 1 min lot, DEMO accounts only
```

## How to extend

- **New agent:** subclass `backend/agents/base.Agent`, implement `_run(ctx)`, and insert it into `Services.agents` in `core/orchestrator.py`. Add its name, color and blurb to `AGENTS` in `frontend/src/lib/types.ts`. It then appears in the Constellation automatically.
- **New instrument:** add an `InstrumentSpec` in `core/indicators.py`, a demo profile in `core/demo_data.BASE`, and the symbol to `INSTRUMENTS` in `config.py`.
- **New veto:** append a `Check` in `core/risk.evaluate`. It shows up in the Guardian trace, the Journal and the "Why this trade?" card.
- **New strategy parameter:** add a field to `StrategyParams` and a slider entry in `PARAM_FIELDS` (`views/SettingsView.tsx`).
- **News calendar:** fill `news_hours_utc` in Settings, or feed it from a calendar API in `RiskRules`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Authorization failed` in the MT5 card | The login, password or server in `.env` is wrong, or the demo account has expired. Log in manually in MT5 (File → Login to Trade Account), then press **Reconnect**. |
| "Broker clock does not match" | Set `MT5_SERVER_TZ` in `.env` to your broker's server time zone (default `Europe/Athens`, UTC+2/+3), then restart. |
| "Mapped to ... which is not BTCUSD/XAUUSD" | The mapped symbol is another product (for example `GOLD` can be Barrick Gold stock). Choose the right one, or ignore it if your broker does not offer that market. |
| "Algo Trading is disabled" | Click the **Algo Trading** button in MT5 so it turns green. |
| Symbol not available | Choose the broker's name under **Settings → MT5 symbols**. |
| Port already in use | Change `API_PORT` in `.env` (default 8766). Vite uses 5174. |
| 3D looks slow | Turn on **Settings → Display → 2D low-power layout** (mobile and weak GPUs switch automatically). |
