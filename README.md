# QUANT PILOT

A seven-agent trading desk with a 5-minute **Liquidity Sweep** strategy for **gold, silver, platinum, palladium and copper**, with a 3D mission-control interface. It starts on the built-in paper account with real prices from **MetaTrader 5**, so MT5 must be open and logged in (a free demo account is enough). A synthetic market is available under **Settings → Market data**.

> **Educational use only. Not financial advice. Trading involves risk of loss.** Nothing here promises profits. Backtests on synthetic or historical data do not predict future results.

---

## 3-command setup

```bash
python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt   # macOS/Linux: .venv/bin/python
npm --prefix frontend install
python run.py                                                                       # or: npm run start
```

`run.py` copies `.env.example` to `.env` on the first run, installs anything missing, then starts:

| Service  | URL |
|----------|-----|
| App      | http://localhost:5173 |
| API      | http://127.0.0.1:8765/api/health (WebSocket at `/ws`) |

Press `Ctrl+C` to stop both. To restart, run `python run.py` again.

**Quick start:** choose where to trade with the account button at the top (**Built-in paper** or a broker's paper account), then open **Strategy** to see what each symbol trades and **Broker** for connections and the trader log.

## Adding the Claude API key

1. Put your key in `.env`: `ANTHROPIC_API_KEY=sk-ant-...`. The model is set by `ANTHROPIC_MODEL` (default `claude-sonnet-5-5`).
2. Restart with `python run.py`. The banner switches to **Analyst: Claude**.

The Analyst receives the Hunter's candidate plus compact context and must return **strict JSON**, which is validated by Pydantic (`AnalystDecision`). On invalid JSON it retries once, then falls back to `NO_TRADE`. Claude can only **refine or reject**: entry and SL are pinned to the Hunter's numbers, and targets are clamped to the candidate's range. Rate limits, timeouts and network errors show a friendly toast, and that setup is scored by the rule-based Analyst instead. Without a key, the rule-based Analyst is used throughout.

## Metal prices

- Chart, desk, Strategy tests and Backtest Lab all use your MT5 broker's prices. Metals your broker does not list are hidden (MetaQuotes-Demo has no copper).
- If MT5 is closed, prices pause and nothing is traded. The desk never switches to other prices on its own.
- Paper trades pay the live spread. Open paper trades and the balance are saved; after a restart every missed 5M candle is applied, so missed stops are still handled.
- Metals close at weekends. The chart then shows the last session, and no trades are opened.
- The sister project trades coins. The shared exchange code is off here unless `.env` has `CRYPTO_BROKERS=on`.

## Trading accounts

The account button at the top and the **Broker** page show both accounts and which one is in use. The **trader log** lists each connection, order and close.

| Account | Set up |
|---|---|
| **Built-in paper** | nothing |
| **MetaTrader 5** | see below |

## Switching from Demo to MetaTrader 5 (Windows only)

1. Install and open **MetaTrader 5**, then log in to your **demo** account.
2. Click **Algo Trading** in the MT5 toolbar so it turns green.
3. Fill in `.env`: `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`, `MT5_PATH` (for example `C:\Program Files\MetaTrader 5\terminal64.exe`). Then restart.
4. In **Settings → Mode**, choose **MT5 live data**, then pick **MetaTrader 5** on the **Broker** page. The pill changes to **MT5 DEMO**.
5. In **Settings → MT5 symbols**, confirm your broker's names (for example `XAUUSDm` or `GOLD`). Candidates are auto-detected.
6. Use **Send test order** (Settings or Signals). It places the minimum lot on the demo account and closes it, so it appears in MT5's Trade tab and then History.

The **MT5 status card** checks the bridge every 10 seconds: terminal connected, Algo Trading, account trade permission, the configured account actually logged in, and symbol availability. Every failure shows the exact fix. If MT5 drops, the desk goes back to the built-in paper account, pauses until MT5 returns, and says so.

**Order flow** (only after Guardian approval): build the request (volume normalized to min/step/max; fill mode FOK → IOC → RETURN), validate SL/TP against the stops and freeze levels, run `order_check`, then `order_send` (with one requote retry), then confirm the fill via `positions_get`. Every step is logged in the **MT5 Execution Log** with its retcode, ticket and fill price. Open positions are then managed: break-even at 1R, 50% partial close at TP1, and a trailing stop toward TP2. Positions and deals sync every 2 seconds, so manual changes in the terminal also appear in the app.

**Safety:** Orders are refused on non-DEMO accounts unless `.env` has `MT5_MODE=live` **and** you unlock Live in Settings by typing `I UNDERSTAND THE RISK`. Each `signal_id` can create at most one order, tracked in SQLite so it holds across restarts. The kill switch blocks new orders and can close every position carrying magic number `20260101`. LLM output never reaches `order_send` without passing AEGIS. The MT5 password is never logged or returned by the API.

On macOS and Linux, the MT5 Python package is unavailable. Only synthetic prices work there.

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
- **Sweep:** the wick pierces the level by 10–25 pips (XAU) or 0.15–0.40% (other metals), coming from inside the range.
- **Volatility scaling (XAU, experimental, off by default):** set **XAU normal candle range** above 0 and sweep depths and the SL buffer widen by (average 5M range over the previous day) ÷ that value, never below 1×. A value of 0.85 did worse than fixed distances on held-out real gold data.
- **Displacement:** a close back inside within 3 candles, with a body ≥ 1.2× the 20-candle average (a volume spike counts as a bonus).
- **Entry / exits:** entry on the confirmation close; SL beyond the wick plus 5 pips (XAU) or 0.1% (other metals); TP1 at 1:2; TP2 at the next liquidity pool (≥ 1:3).
- **AEGIS vetoes:** spread, risk per trade (1% default, 2% maximum, automatic lot sizing), 4% daily drawdown kill, max open trades, RR ≥ 1:2, confidence ≥ 7, session filter (London/NY), news-hour filter, duplicate/cooldown, kill switch.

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
| "Mapped to ... which is not XAUUSD" | The mapped symbol is another product (for example `GOLD` can be Barrick Gold stock). Choose the right one, or ignore it if your broker does not offer that market. |
| "Algo Trading is disabled" | Click the **Algo Trading** button in MT5 so it turns green. |
| Symbol not available | Choose the broker's name under **Settings → MT5 symbols**. |
| Port already in use | Change `API_PORT` in `.env` (default 8765). Vite uses 5173. |
| 3D looks slow | Turn on **Settings → Display → 2D low-power layout** (mobile and weak GPUs switch automatically). |
