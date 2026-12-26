"""QUANT PILOT API: REST + WebSocket streaming of live agent events.

Run:  python -m uvicorn backend.main:app --port 8000
Educational use only. Not financial advice. Trading involves risk of loss.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .agents import PIPELINE_ORDER
from .config import CONFIRM_PHRASE, EXCHANGE_FEE_PCT, INSTRUMENTS, settings
from .core.backtest import run_backtest
from .core.brokers import BrokerError
from .core.events import EventHub
from .core.exchange import EXCHANGES, LABELS, ExchangeError
from .core.indicators import SPECS, session_info
from .core.orchestrator import Orchestrator, Services
from .core.risk import RiskRules
from .core.strategy import StrategyParams
from .core.trend import run_trend_backtest
from .strategies import BUILTIN, STRATEGIES, known
from .strategies.backtest import run as run_plugin

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("quantpilot.api")

hub = EventHub()
services: Optional[Services] = None
orchestrator: Optional[Orchestrator] = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global services, orchestrator
    hub.bind(asyncio.get_running_loop())
    services = Services(settings, hub)
    orchestrator = Orchestrator(services)
    pump = asyncio.create_task(hub.pump())
    await orchestrator.start()
    log.info("QUANT PILOT ready · %r", settings)
    yield
    await orchestrator.stop()
    pump.cancel()


app = FastAPI(title="QUANT PILOT", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                   allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(Exception)
async def friendly_errors(_: Request, exc: Exception) -> JSONResponse:
    """Never leak stack traces to the UI."""
    log.exception("Unhandled API error")
    return JSONResponse(status_code=500, content={"ok": False, "message": "Something went wrong on the desk. It has been logged; please retry."})


def svc() -> Services:
    assert services is not None
    return services


def orch() -> Orchestrator:
    assert orchestrator is not None
    return orchestrator


# ============================================================ read endpoints
@app.get("/api/health")
async def health() -> dict:
    s = svc()
    return {"ok": True, "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
            "analyst": s.analyst.mode, "cycles": s.state.cycles, "ws_clients": len(hub.clients), "events_sent": hub.sent,
            "mt5_available": s.mt5.available, "mt5_connected": s.mt5.connected, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/state")
async def state() -> dict:
    s = svc()
    return {
        "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
        "banner": s.state.banner, "analyst_mode": s.analyst.mode, "model": settings.anthropic_model,
        "instruments": list(s.instruments()), "prices": s.last_prices, "pipeline": PIPELINE_ORDER,
        "kpis": s.kpis(), "positions": s.positions(), "equity_curve": s.paper.equity_curve[-600:],
        "last_cycle": s.state.last_cycle,
        "session": session_info(datetime.fromtimestamp(s.clock(), tz=timezone.utc)),
        "rules": s.rules.to_dict(), "params": s.params.to_dict(), "symbols": s.symbols, "tests": s.db.kv_get("tests", {}),
        "accounts": s.accounts(), "strategies": {i: s.strategy_for(i) for i in s.instruments()},
        "strategy_list": [{"id": k, "label": v} for k, v in BUILTIN.items()] + [{"id": k, "label": v.label} for k, v in STRATEGIES.items()],
        "default_strategy": s.default_strategy,
        "mt5": s.mt5.last_health, "mt5_sync": s.state.mt5_sync, "confirm_phrase": CONFIRM_PHRASE,
        "kill_switch": s.guardian_state.kill_switch, "mt5_mode_env": settings.mt5_mode,
        "exchanges": [{"id": k, "label": LABELS[k], "instruments": list(f.instruments), "fee_pct": EXCHANGE_FEE_PCT[k]} for k, f in s.exchanges.items()],
    }


@app.get("/api/candles")
async def candles(instrument: str = "XAUUSD", n: int = 400) -> dict:
    s = svc()
    if instrument not in s.instruments():
        return {"ok": False, "message": f"{instrument} is not available from this market data.", "candles": [], "last_cycle": None}
    n = max(50, min(n, 2000))
    if s.state.data_source == "mt5" and s.mt5.connected:
        data = await asyncio.to_thread(s.mt5.rates, instrument, "M5", n)
    elif s.state.data_source in EXCHANGES:
        try:
            data = await asyncio.to_thread(s.exchanges[s.state.data_source].rates, instrument, n)
        except ExchangeError as exc:
            return {"ok": False, "message": str(exc), "candles": [], "last_cycle": None}
    else:
        data = s.feed.candles(instrument, n)
    return {"ok": True, "instrument": instrument, "candles": data, "last_cycle": s.state.last_cycle.get(instrument)}


@app.get("/api/journal")
async def journal(limit: int = 150, outcome: Optional[str] = None) -> dict:
    s = svc()
    return {"decisions": s.db.decisions(limit, outcome), "trades": s.db.trades(200), "reviews": s.db.reviews()}


@app.get("/api/mt5/log")
async def mt5_log(limit: int = 100) -> dict:
    return {"log": svc().db.mt5_log(limit)}


# ============================================================ control endpoints
class ModeBody(BaseModel):
    data_source: Optional[str] = None
    execution: Optional[str] = None


@app.post("/api/mode")
async def set_mode(body: ModeBody) -> dict:
    s = svc()
    held = [p for p in s.paper.open_positions() if p.venue != "paper"]
    if held and (body.execution not in (None, s.state.execution) or body.data_source not in (None, s.state.data_source)):
        return {"ok": False, "message": f"Close your {len(held)} open broker trade(s) first."}
    if s.broker() and body.execution is None and body.data_source not in (None, *EXCHANGES):
        return {"ok": False, "message": "This account trades coins at exchange prices. Choose another trading account first."}
    if body.execution == "mt5":
        h = await asyncio.to_thread(s.mt5.health)
        if not s.mt5.is_ready():
            fix = h["issues"][0]["fix"] if h.get("issues") else "Connect MetaTrader 5 first."
            return {"ok": False, "message": f"MT5 execution unavailable. {fix}"}
        s.switch_source("mt5")
        s.state.execution = "mt5"
        s.db.kv_set("execution", "paper")  # MT5 orders are never resumed on their own after a restart
    elif body.execution == "paper" and not s.broker():
        s.state.execution = "paper"
    elif body.execution == "paper" or body.execution in s.brokers:
        problem = await asyncio.to_thread(s.use_account, body.execution)
        if problem:
            return {"ok": False, "message": problem}
    if body.data_source == "demo":
        if s.state.execution == "mt5":
            return {"ok": False, "message": "MT5 execution needs MT5 data. Switch execution to Paper first."}
        s.switch_source("demo")
    elif body.data_source == "mt5":
        if not s.mt5.connected:
            return {"ok": False, "message": "MT5 is not connected: staying on Demo data."}
        s.switch_source("mt5")
    elif body.data_source in EXCHANGES:
        if s.state.execution == "mt5":
            return {"ok": False, "message": "MT5 execution needs MT5 data. Switch execution to Paper first."}
        try:
            await asyncio.to_thread(s.exchanges[body.data_source].rates, "BTCUSD")
        except ExchangeError as exc:
            return {"ok": False, "message": f"{exc} Market data unchanged."}
        s.switch_source(body.data_source)
    s.state.banner = None
    s.state.last_seen_bar.clear()
    s.guardian_state.day_start_equity = s.equity()
    hub.emit("mode", {"mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
                      "instruments": list(s.instruments()), "accounts": s.accounts(),
                      "strategies": {i: s.strategy_for(i) for i in s.instruments()}})
    return {"ok": True, "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution}


class SettingsBody(BaseModel):
    rules: dict[str, Any] = {}
    params: dict[str, Any] = {}
    validate_only: bool = False


def _setting_errors(rules: RiskRules, params: StrategyParams, new_rules: dict, new_params: dict) -> list[str]:
    """Problems with proposed values, checked together with the current ones."""
    try:
        errors = rules.validate(new_rules) if new_rules else []
        p = {**params.to_dict(), **new_params}
        if float(p["xau_min_depth_pips"]) >= float(p["xau_max_depth_pips"]):
            errors.append("XAU minimum sweep depth must be below the maximum.")
        if float(p["btc_min_depth_pct"]) >= float(p["btc_max_depth_pct"]):
            errors.append("Crypto minimum sweep depth must be below the maximum.")
        if not 5 <= int(p["trend_days"]) <= 100:
            errors.append("Trend breakout days must be between 5 and 100.")
        if not 1 <= float(p["trend_atr_mult"]) <= 10:
            errors.append("Trend stop distance must be between 1 and 10.")
        if float(p["displacement_mult"]) < 1.0:
            errors.append("Displacement multiplier must be at least 1.0x.")
        min_rr = float({**rules.to_dict(), **new_rules}["min_rr"])
        if float(p["tp1_rr"]) < min_rr:
            errors.append(f"TP1 RR cannot be below the Guardian's minimum (1:{min_rr:g}).")
    except (TypeError, ValueError):
        return ["Every setting must be a number."]
    return errors


@app.put("/api/settings")
async def update_settings(body: SettingsBody) -> dict:
    s = svc()
    errors = _setting_errors(s.rules, s.params, body.rules, body.params)
    for sym in s.symbols:  # a shared change must not break a symbol that keeps part of its own settings
        own = s.symbols[sym]
        merged = _setting_errors(s.rules, s.params, {**body.rules, **own.get("rules", {})}, {**body.params, **own.get("params", {})})
        errors += [f"{sym}: {e}" for e in merged if e not in errors]
    if errors or body.validate_only:
        return {"ok": not errors, "errors": errors}
    if body.rules:
        s.rules.update(body.rules)
        s.db.kv_set("rules", s.rules.to_dict())
    if body.params:
        s.params.update(body.params)
        s.db.kv_set("params", s.params.to_dict())
    hub.emit("settings", {"rules": s.rules.to_dict(), "params": s.params.to_dict()})
    return {"ok": True, "errors": [], "rules": s.rules.to_dict(), "params": s.params.to_dict()}


# Limits for the whole account (drawdown, open trades, max risk, news, sessions) stay shared on purpose.
SYMBOL_RULES = {"risk_per_trade_pct", "min_rr", "min_confidence", "cooldown_minutes", "max_cost_r"}


class SymbolBody(BaseModel):
    enabled: bool = True
    strategy: Optional[str] = None  # None: the default strategy
    rules: dict[str, float] = {}
    params: dict[str, float] = {}


@app.put("/api/symbols/{instrument}")
async def update_symbol(instrument: str, body: SymbolBody) -> dict:
    """Replace one symbol's own settings. Anything left out follows the shared settings."""
    s = svc()
    if instrument not in SPECS:
        return {"ok": False, "errors": [f"Unknown instrument {instrument}"]}
    if body.strategy and not known(body.strategy):
        return {"ok": False, "errors": [f"Unknown strategy {body.strategy}."]}
    unknown = (set(body.rules) - SYMBOL_RULES) | (set(body.params) - set(s.params.to_dict()))
    errors = [f"{k} cannot be set per symbol." for k in sorted(unknown)] or _setting_errors(s.rules, s.params, body.rules, body.params)
    if errors:
        return {"ok": False, "errors": errors}

    def typed(shared: Any, values: dict) -> dict:
        return {k: type(getattr(shared, k))(v) for k, v in values.items()}

    before = {i: s.strategy_for(i) for i in s.instruments()}
    own = {"enabled": body.enabled, "rules": typed(s.rules, body.rules), "params": typed(s.params, body.params)}
    if body.strategy and body.strategy != s.default_strategy:
        own["strategy"] = body.strategy
    if own == {"enabled": True, "rules": {}, "params": {}}:
        s.symbols.pop(instrument, None)
    else:
        s.symbols[instrument] = own
    s.db.kv_set("symbols", s.symbols)
    return {"ok": True, "errors": [], "symbols": s.symbols, "strategies": _strategies_changed(s, before)}


def _strategies_changed(s: Services, before: dict[str, str]) -> dict[str, str]:
    """Tell the UI which strategy each coin trades now. A coin that changed drops the old strategy's setup."""
    now = {i: s.strategy_for(i) for i in s.instruments()}
    for i, strategy in now.items():
        if before.get(i) != strategy:
            s.state.last_cycle.pop(i, None)
    hub.emit("symbols", {"symbols": s.symbols, "strategies": now})
    return now


@app.get("/api/strategies")
async def list_strategies() -> dict:
    """Every strategy that can be selected; plug-ins with their settings and simulated account."""
    s = svc()
    return {"default": s.default_strategy, "selected": {i: s.strategy_for(i) for i in s.instruments()},
            "strategies": [{"id": k, "label": v, "builtin": True} for k, v in BUILTIN.items()] + [d.info() for d in s.desks.values()]}


class StrategyChoice(BaseModel, extra="forbid"):
    strategy: str


@app.put("/api/strategies/default")
async def choose_strategy(body: StrategyChoice) -> dict:
    """Strategy for every coin without its own choice. Applies from the next candle; open trades keep their own exits."""
    s = svc()
    if not known(body.strategy):
        return {"ok": False, "errors": [f"Unknown strategy {body.strategy}."]}
    before = {i: s.strategy_for(i) for i in s.instruments()}
    s.default_strategy = body.strategy
    s.db.kv_set("default_strategy", body.strategy)
    return {"ok": True, "errors": [], "default": body.strategy, "strategies": _strategies_changed(s, before)}


class StrategyOptions(BaseModel, extra="forbid"):
    options: dict[str, Any]


@app.put("/api/strategies/{strategy}/options")
async def set_strategy_options(strategy: str, body: StrategyOptions) -> dict:
    """Replace a plug-in's settings. Anything left out goes back to its default."""
    desk = svc().desks.get(strategy)
    if desk is None:
        return {"ok": False, "errors": ["Only plug-in strategies have their own settings here."]}
    errors = desk.set_options(body.options)
    return {"ok": not errors, "errors": errors, "options": desk.options.to_dict()}


class KillBody(BaseModel):
    engaged: bool
    close_all: bool = False


@app.post("/api/kill")
async def kill(body: KillBody) -> dict:
    return await asyncio.to_thread(orch().engage_kill_switch, body.engaged, body.close_all)


@app.post("/api/paper/close/{pos_id}")
async def paper_close(pos_id: str) -> dict:
    s = svc()
    pos = s.paper.positions.get(pos_id)
    for desk in s.desks.values():
        if pos is None and (sold := await asyncio.to_thread(desk.close, pos_id, "Manual close")):
            return {"ok": True, "position": sold.model_dump()}
    if not pos:
        return {"ok": False, "message": "Position not found (it may have just closed)."}
    try:
        await asyncio.to_thread(s.close_position, pos, s.last_price(pos.instrument), "Manual close", s.clock())
    except BrokerError as exc:
        return {"ok": False, "message": str(exc)}
    d = pos.model_dump()
    hub.emit("position_event", {"instrument": pos.instrument, "type": "manual", "position": d})
    return {"ok": True, "position": d}


def _save_test(s: Services, body: "BacktestBody", strategy: str, days: int, res: dict) -> None:
    last = {"source": body.source, "strategy": strategy, "days": days, "at": time.time(), "rules": s.rules_for(body.instrument).to_dict(),
            "params": s.params_for(body.instrument).to_dict(), **{k: res["stats"][k] for k in ("return_pct", "trades", "profit_factor", "max_drawdown_pct")}}
    s.db.kv_set("tests", {**(s.db.kv_get("tests", {}) or {}), body.instrument: last})
    hub.emit("tests", {body.instrument: last})


TREND_TEST_DAYS = 1825  # five years: the daily trend makes only a few trades a year


async def _trend_backtest(s: Services, body: "BacktestBody") -> dict:
    """Test the daily trend on up to five years of real daily candles."""
    inst = body.instrument
    try:
        days = await asyncio.to_thread(s.exchanges[body.source].daily_history, inst, TREND_TEST_DAYS)
    except ExchangeError as exc:
        return {"ok": False, "message": str(exc)}
    if len(days) < 60:
        return {"ok": False, "message": f"Only {len(days)} days of {inst} prices are available: too few to test."}
    res = await asyncio.to_thread(run_trend_backtest, {inst: days}, {inst: s.rules_for(inst)}, {inst: s.params_for(inst)}, settings.starting_balance,
                                  EXCHANGE_FEE_PCT[body.source])
    _save_test(s, body, "trend", len(days), res)
    return {"ok": True, "source": body.source, **res}


async def _plugin_backtest(s: Services, body: "BacktestBody", strategy: str) -> dict:
    desk, days = s.desks[strategy], max(10, min(body.days, 180))
    try:
        history = await asyncio.to_thread(s.exchanges[body.source].history, body.instrument, days + desk.strategy.warmup_days,
                                          lambda x: hub.emit("backtest_progress", {"progress": round(x * 0.7, 3)}))
    except ExchangeError as exc:
        return {"ok": False, "message": str(exc)}
    if len(history) < 1000:
        return {"ok": False, "message": f"Only {len(history)} candles of {body.instrument} history are available."}
    res = await asyncio.to_thread(run_plugin, desk.strategy, {body.instrument: history}, desk.options, settings.starting_balance, EXCHANGE_FEE_PCT[body.source],
                                  history[-1]["time"] - days * 86400, desk.universe, lambda x: hub.emit("backtest_progress", {"progress": round(0.7 + x * 0.3, 3)}))
    _save_test(s, body, strategy, days, res)
    return {"ok": True, "source": body.source, **res}


class BacktestBody(BaseModel):
    instrument: str = "XAUUSD"
    days: int = 45
    seed: int = 42
    source: Literal["demo", "mt5", "binance", "coinbase", "kraken"] = "demo"
    strategy: Optional[str] = None  # None: what the symbol trades with this price source


@app.post("/api/backtest")
async def backtest(body: BacktestBody) -> dict:
    s = svc()
    if body.instrument not in (s.exchanges[body.source].instruments if body.source in EXCHANGES else INSTRUMENTS):
        return {"ok": False, "message": f"{LABELS.get(body.source, 'This price source')} does not offer {body.instrument}."}
    strategy = (body.strategy or s.strategy_for(body.instrument, body.source)) if body.source in EXCHANGES else "sweep"
    if not known(strategy):
        return {"ok": False, "message": f"Unknown strategy {strategy}."}
    if strategy == "trend":
        return await _trend_backtest(s, body)
    if strategy in s.desks:
        return await _plugin_backtest(s, body, strategy)
    days = max(10, min(body.days, 180))

    def prog(x: float) -> None:
        hub.emit("backtest_progress", {"progress": round(x, 3)})

    history = None
    if body.source == "mt5":
        if not s.mt5.connected:
            return {"ok": False, "message": "MT5 is not connected. Open MetaTrader 5, or use synthetic data."}
        history = await asyncio.to_thread(s.mt5.history, body.instrument, days)
        if len(history) < 1000:
            wrong = s.mt5.symbol_error(body.instrument)
            return {"ok": False, "message": wrong or f"Only {len(history)} candles of {body.instrument} history are available in MT5."}
    elif body.source in EXCHANGES:
        try:
            history = await asyncio.to_thread(s.exchanges[body.source].history, body.instrument, days)
        except ExchangeError as exc:
            return {"ok": False, "message": str(exc)}
        if len(history) < 1000:
            return {"ok": False, "message": f"Only {len(history)} candles of {body.instrument} history are available."}
    fee = EXCHANGE_FEE_PCT.get(body.source, 0.0)
    res = await asyncio.to_thread(run_backtest, body.instrument, days, s.rules_for(body.instrument), s.params_for(body.instrument), settings.starting_balance, history, body.seed, prog, fee)
    if history:  # the Strategy tab shows each symbol's latest test on real prices
        _save_test(s, body, "sweep", days, res)
    return {"ok": True, "source": body.source, **res}


@app.post("/api/review")
async def review_now() -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    text = await asyncio.to_thread(orch().write_review, day)
    return {"ok": True, "day": day, "text": text}


# ============================================================ trading accounts
@app.get("/api/accounts")
async def accounts() -> dict:
    s = svc()
    mt5 = [{"id": -i - 1, "ts": r["ts"], "account": "mt5", "kind": r["kind"], "instrument": r["symbol"], "side": "", "qty": r["volume"], "price": r["price"],
            "order_id": str(r["ticket"] or ""), "message": r["message"]} for i, r in enumerate(s.db.mt5_log(100))]
    return {"accounts": s.accounts(), "log": sorted(s.db.trader_log(200) + mt5, key=lambda r: -r["ts"])[:200]}


@app.post("/api/accounts/{account}/check")
async def check_account(account: str) -> dict:
    s = svc()
    if account in s.brokers:
        r = await asyncio.to_thread(s.brokers[account].check)
        s.log_order(account, "connected" if r["connected"] else "disconnected", r["message"])
    elif account == "mt5":
        await asyncio.to_thread(s.mt5.connect)
        await asyncio.to_thread(s.mt5.health)
    hub.emit("accounts", s.accounts())
    return {"ok": True, "accounts": s.accounts()}


@app.post("/api/accounts/{account}/test-order")
async def test_broker_order(account: str) -> dict:
    """Buy about $20 of Bitcoin on a broker's paper account and sell it again, to prove that orders work."""
    s = svc()
    broker = s.brokers.get(account)
    if not broker:
        return {"ok": False, "message": "Unknown broker account."}

    def round_trip() -> str:
        price = s.exchanges["binance"].rates("BTCUSD")[-1]["close"]
        tag = f"qp-t-{int(time.time())}"
        with s.trade_lock:
            bought = broker.buy("BTCUSD", 20 / price, price, tag + "-b")
            s.log_order(account, "filled", "Test order: bought", "BTCUSD", "BUY", bought.qty, bought.price, bought.order_id)
            sold = broker.sell("BTCUSD", bought.qty, tag + "-s")
        if not sold:
            raise BrokerError("The test purchase could not be sold again.")
        s.log_order(account, "filled", "Test order: sold again", "BTCUSD", "SELL", sold.qty, sold.price, sold.order_id)
        return f"Bought and sold {bought.qty:g} BTC on {broker.label}."

    try:
        msg = await asyncio.to_thread(round_trip)
    except (BrokerError, ExchangeError) as exc:
        s.log_order(account, "failed", f"Test order: {exc}", "BTCUSD")
        return {"ok": False, "message": str(exc)}
    return {"ok": True, "message": msg}


# ============================================================ MT5 endpoints
@app.get("/api/mt5/status")
async def mt5_status() -> dict:
    s = svc()
    return {**(await asyncio.to_thread(s.mt5.health)), "mode": s.mode_label()}


@app.get("/api/mt5/symbols")
async def mt5_symbols() -> dict:
    s = svc()
    return {"candidates": await asyncio.to_thread(s.mt5.detect_symbols), "mapping": s.mt5.symbol_map}


class SymbolMapBody(BaseModel):
    mapping: dict[str, str]


@app.put("/api/mt5/symbols")
async def mt5_set_symbols(body: SymbolMapBody) -> dict:
    s = svc()
    errors = {k: s.mt5.symbol_error(k, v) for k, v in body.mapping.items() if v} if s.mt5.available else {}
    s.mt5.set_symbol_map({k: v for k, v in body.mapping.items() if not errors.get(k)})
    h = await asyncio.to_thread(s.mt5.health)
    rejected = [e for e in errors.values() if e]
    return {"ok": not rejected, "message": " ".join(rejected), "mapping": s.mt5.symbol_map, "symbols": h.get("symbols", {})}


class LiveBody(BaseModel):
    enable: bool
    phrase: str = ""


@app.post("/api/mt5/live")
async def mt5_live(body: LiveBody) -> dict:
    s = svc()
    if not body.enable:
        s.mt5.live_unlocked = False
        return {"ok": True, "live_unlocked": False, "message": "Live trading locked. DEMO ACCOUNT ONLY."}
    if settings.mt5_mode != "live":
        return {"ok": False, "live_unlocked": False,
                "message": "Live is hard-disabled: set MT5_MODE=live in .env and restart to allow unlocking."}
    if body.phrase.strip() != CONFIRM_PHRASE:
        return {"ok": False, "live_unlocked": False, "message": f'Type exactly "{CONFIRM_PHRASE}" to unlock live trading.'}
    s.mt5.live_unlocked = True
    s.toast("error", "LIVE TRADING UNLOCKED", "Orders may now be sent to a real-money account. Risk of loss is real.")
    return {"ok": True, "live_unlocked": True, "message": "Live trading unlocked for this session."}


class TestOrderBody(BaseModel):
    instrument: str = "XAUUSD"


@app.post("/api/mt5/test-order")
async def mt5_test_order(body: TestOrderBody) -> dict:
    s = svc()
    if not s.mt5.is_ready():
        h = s.mt5.last_health
        return {"ok": False, "message": h["issues"][0]["fix"] if h.get("issues") else "MT5 is not connected."}
    res = await asyncio.to_thread(s.mt5.send_test_order, body.instrument, 3.0)
    s.toast("success" if res.get("ok") else "error", "MT5 test order", res.get("message", ""))
    return res


@app.post("/api/mt5/close/{ticket}")
async def mt5_close(ticket: int) -> dict:
    res = await asyncio.to_thread(svc().mt5.close_position, ticket, None, "Manual close")
    return res.to_dict()


@app.post("/api/mt5/reconnect")
async def mt5_reconnect() -> dict:
    s = svc()
    await asyncio.to_thread(s.mt5.connect)
    return await asyncio.to_thread(s.mt5.health)


# ============================================================ websocket
@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    hub.clients.add(websocket)
    s = svc()
    await websocket.send_json({"type": "hello", "data": {"mode": s.mode_label(), "pipeline": PIPELINE_ORDER}})
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_json({"type": "pong", "data": {}})
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(websocket)
