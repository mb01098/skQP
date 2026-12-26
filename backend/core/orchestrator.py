"""Orchestrator: owns all services and runs the 7-agent pipeline every 5M candle close."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from typing import Any, Optional

from ..agents import (AnalystAgent, CartographerAgent, ChroniclerAgent, ExecutionerAgent, GuardianAgent, HunterAgent,
                      PIPELINE_ORDER, ScoutAgent)
from ..agents.base import CycleContext
from ..agents.chronicler import build_daily_review
from ..config import CRYPTO, INSTRUMENTS, Settings
from .brokers import BROKERS, Broker, BrokerError
from .db import Database
from .demo_data import DemoFeed
from .events import EventHub
from .exchange import BAR, EXCHANGES, ExchangeError, ExchangeFeed
from .indicators import session_info
from .models import AgentStatus, Position
from .mt5_client import MT5Bridge
from .paper_engine import PaperEngine
from .risk import GuardianState, RiskRules
from .strategy import StrategyParams
from .trend import DAY, atr_series, next_stop

log = logging.getLogger("quantpilot.orchestrator")

MT5_WAITING = "Waiting for MetaTrader 5: open it and log in to get live metal prices. Nothing is traded until then."
MT5_CATCH_UP = 5000  # 5M candles read after a restart or outage (over three weeks of metals trading)


@dataclass
class RuntimeState:
    data_source: str = "demo"  # demo | mt5 (with CRYPTO_BROKERS=on also binance | coinbase | kraken)
    execution: str = "paper"  # paper | mt5 | binance_testnet | alpaca
    paused: bool = False
    banner: Optional[str] = None
    cycles: int = 0
    last_cycle: dict[str, dict] = field(default_factory=dict)
    mt5_sync: dict = field(default_factory=lambda: {"positions": [], "deals": []})
    last_seen_bar: dict[str, int] = field(default_factory=dict)


class Services:
    """Dependency container passed to agents through the cycle context."""

    def __init__(self, settings: Settings, hub: EventHub, mt5_module: Any = None) -> None:
        self.settings = settings
        self.hub = hub
        self.db = Database(settings.db_path)
        self.rules = RiskRules(**(self.db.kv_get("rules", {}) or {}))
        self.params = StrategyParams(**(self.db.kv_get("params", {}) or {}))
        self.symbols: dict[str, dict] = self.db.kv_get("symbols", {}) or {}  # only what differs from the shared settings
        self.guardian_state = GuardianState()
        self.state = RuntimeState()
        self.feed = DemoFeed(INSTRUMENTS)
        self.exchanges = {name: ExchangeFeed(name) for name in EXCHANGES} if settings.crypto_brokers else {}
        self.brokers: dict[str, Broker] = {} if not settings.crypto_brokers else {
            "binance_testnet": BROKERS["binance_testnet"](settings.binance_testnet_key, settings.binance_testnet_secret),
            "alpaca": BROKERS["alpaca"](settings.alpaca_paper_key, settings.alpaca_paper_secret)}
        self.trade_lock = threading.RLock()  # one order at a time, so a trade cannot be closed twice
        self.paper = PaperEngine(settings.starting_balance)
        self.mt5 = MT5Bridge(self.db, login=settings.mt5_login, password=settings.mt5_password, server=settings.mt5_server,
                             path=settings.mt5_path, magic=settings.mt5_magic, deviation=settings.mt5_deviation,
                             mt5_module=mt5_module, allow_live_env=settings.mt5_mode == "live",
                             server_tz=settings.mt5_server_tz, instruments=INSTRUMENTS,
                             on_event=lambda kind, payload: self.hub.emit(kind, payload))
        self.analyst = AnalystAgent(settings.anthropic_api_key, settings.anthropic_model, settings.analyst_timeout_s)
        self.agents = [ScoutAgent(), CartographerAgent(), HunterAgent(), self.analyst, GuardianAgent(),
                       ExecutionerAgent(), ChroniclerAgent()]
        self.trades_taken = 0
        self.last_prices: dict[str, float] = {}
        self.paper_seen: dict[str, int] = {}  # last 5M candle applied to saved trades before a restart

    # ---------------------------------------------------------------- helpers used by agents
    def instruments(self) -> tuple[str, ...]:
        """Markets the desk trades with the current price source."""
        feed = self.exchanges.get(self.state.data_source)
        if feed:
            return feed.instruments
        offered = (self.mt5.last_health.get("symbols") or {}) if self.state.data_source == "mt5" else {}
        return tuple(i for i in INSTRUMENTS if offered.get(i, True)) or INSTRUMENTS  # hide what the broker does not list

    def rules_for(self, instrument: str) -> RiskRules:
        """Shared rules with this symbol's own values on top."""
        return replace(self.rules, **self._own(instrument, "rules", RiskRules))

    def params_for(self, instrument: str) -> StrategyParams:
        return replace(self.params, **self._own(instrument, "params", StrategyParams))

    def _own(self, instrument: str, kind: str, cls: type) -> dict:
        known = {f.name for f in fields(cls)}
        return {k: v for k, v in self.symbols.get(instrument, {}).get(kind, {}).items() if k in known}

    def symbol_enabled(self, instrument: str) -> bool:
        return self.symbols.get(instrument, {}).get("enabled", True)

    def strategy_for(self, instrument: str, source: Optional[str] = None) -> str:
        """Coins on real exchange prices trade the daily trend unless Strategy says otherwise; gold, MT5 and Demo trade sweeps."""
        if (source or self.state.data_source) not in EXCHANGES:
            return "sweep"
        return self.symbols.get(instrument, {}).get("strategy", "trend")

    def broker(self) -> Optional[Broker]:
        """The outside broker whose paper account is selected, if any."""
        return self.brokers.get(self.state.execution)

    def log_order(self, account: str, kind: str, message: str, instrument: str = "", side: str = "", qty: Optional[float] = None,
                  price: Optional[float] = None, order_id: str = "") -> None:
        self.hub.emit("trader_log", self.db.log_trader(account, kind, message, instrument, side, qty, price, order_id))

    def accounts(self) -> list[dict]:
        """Every account the desk can trade on, and which one is in use."""
        def row(id_: str, label: str, **kw: Any) -> dict:
            base = {"id": id_, "label": label, "selected": self.state.execution == id_, "configured": True, "connected": True, "message": "",
                    "account": None, "coins": [], "note": "", "signup": "", "env": []}
            return {**base, **kw}

        out = [row("paper", "Built-in paper", message="Ready.", coins=list(CRYPTO if self.exchanges else self.instruments()), note="Simulated on this computer with real prices, spread and fees. No sign-up.")]
        for b in self.brokers.values():
            out.append(row(b.id, b.label, configured=b.configured, coins=list(b.coins), note=b.note, signup=b.signup, env=list(b.env),
                           **{k: b.last[k] for k in ("connected", "message", "account")}))
        h = self.mt5.last_health or {}
        acc, issues = h.get("account") or {}, h.get("issues") or []
        ready = self.mt5.connected and self.mt5.is_ready()
        out.append(row("mt5", "MetaTrader 5", configured=bool(acc), connected=ready, coins=[i for i in INSTRUMENTS if (h.get("symbols") or {}).get(i)],
                       message=("Connected." if not issues else issues[0]["message"]) if ready else (issues[0]["fix"] if issues else "Open MetaTrader 5 and log in."),
                       note="Gold, silver and other metals with the 5-minute strategy, if your MT5 broker offers them.",
                       account={"number": f"…{str(acc['login'])[-4:]} · {acc.get('server', '')} · {acc.get('trade_mode', '')}", "cash": acc.get("balance"),
                                "equity": acc.get("equity"), "currency": acc.get("currency", "")} if acc.get("login") else None))
        return out

    def use_account(self, account: str) -> Optional[str]:
        """Trade on the built-in paper account or a broker's. Returns why not, or None when switched (blocking)."""
        if account == self.state.execution:
            return None
        held = [p for p in self.paper.open_positions() if p.venue != "paper"]
        if held:
            return f"Close your {len(held)} open trade(s) on {self.brokers[held[0].venue].label} first: their stops only work while that account is selected."
        broker = self.brokers.get(account)
        if broker and not broker.check()["connected"]:
            return broker.last["message"]
        with self.trade_lock:
            self.close_paper("Trading account changed")
            self.save_paper()
            self.state.execution = account
            self.paper.positions, self.paper.balance = {}, self.settings.starting_balance
            if self.state.data_source in EXCHANGES:
                self.load_paper()
            else:
                self.switch_source("binance")  # loads the account too
        self.db.kv_set("execution", account)
        self.guardian_state.day_start_equity = self.equity()
        self.log_order(account, "connected", f"Now trading on {broker.label if broker else 'the built-in paper account'}.")
        return None

    def record_trade(self, trade: dict) -> None:
        """Journal a closed trade, marking synthetic ones so they never count in a real-price account."""
        self.db.record_trade({**trade, "venue": "demo"} if self.state.data_source == "demo" else trade)

    def close_position(self, pos: Position, price: float, reason: str, ts: float) -> bool:
        """Close a trade and journal it. A broker trade is sold there first and booked at the broker's price (blocking).

        False if it was already closed. Raises BrokerError, and keeps the trade open, when the broker did not sell.
        """
        with self.trade_lock:
            if pos.id not in self.paper.positions:
                return False
            order_id = ""
            if pos.venue != "paper":
                broker = self.brokers[pos.venue]
                pos.exit_reason = reason
                try:
                    fill = broker.sell(pos.instrument, pos.volume, f"qp-s-{pos.id}-{pos.exits}")
                    if fill and fill.qty < pos.volume * 0.98:  # Alpaca takes its fee in coins, so slightly less is normal
                        self.paper.close_part(pos, fill.price, fill.qty)
                        pos.exits += 1
                        raise BrokerError(f"{broker.label} sold only {fill.qty:g} {pos.instrument}; the rest will be tried again.")
                except BrokerError as exc:
                    self.log_order(pos.venue, "failed", str(exc), pos.instrument, "SELL", pos.volume, None)
                    self.save_paper()
                    raise
                if fill:
                    price, order_id = fill.price, fill.order_id
                else:
                    reason = "No longer held at the broker"
            self.paper._close(pos, price, reason, ts)
            self.record_trade(pos.model_dump())
            self.save_paper()
        self.log_order(pos.venue, "filled" if pos.venue == "paper" or order_id else "note", f"{reason} · result ${pos.realized_pnl:,.2f}",
                       pos.instrument, "SELL" if pos.direction == "LONG" else "BUY", pos.initial_volume, price, order_id)
        return True

    def save_paper(self) -> None:
        """Keep the account in use across restarts. Synthetic prices are never saved."""
        if self.state.data_source != "demo":
            seen = {p.instrument: self.state.last_seen_bar.get(p.instrument) or self.paper_seen.get(p.instrument) or int(p.opened_at)
                    for p in self.paper.open_positions()}
            self.db.kv_set(f"account:{self.state.execution}", {"source": self.state.data_source, "balance": self.paper.balance, "seen": seen,
                                     "positions": [p.model_dump() for p in self.paper.open_positions()]})

    def load_paper(self) -> None:
        """Continue with the saved paper account. Open trades return only on the exchange they were opened with."""
        saved = self.db.kv_get(f"account:{self.state.execution}")
        if self.db.kv_get(f"first_row:{self.state.execution}") is None:
            self.db.kv_set(f"first_row:{self.state.execution}", self.db.last_trade_row())
        if not saved:
            return
        self.paper.balance = float(saved["balance"])
        if saved["source"] == self.state.data_source:
            self.paper.positions = {p["id"]: Position(**p) for p in saved["positions"]}
            self.paper_seen = {k: int(v) for k, v in saved["seen"].items()}
        self.paper.equity_curve = [{"time": int(time.time()), "equity": self.paper.equity()}]

    def close_paper(self, reason: str) -> list[str]:
        """Close every open trade of the desk and journal it. Trades a broker did not sell stay open and are reported."""
        closed = []
        for p in self.paper.open_positions():
            try:
                if self.close_position(p, self.last_price(p.instrument), reason, time.time()):
                    closed.append(p.id)
            except BrokerError as exc:
                self.toast("error", f"{p.instrument} not closed", str(exc))
        return closed

    def switch_source(self, source: str) -> None:
        """Change the price source. Open paper trades are closed first: another source's price would book a false profit or loss."""
        if source == self.state.data_source:
            return
        closed = self.close_paper("Market data changed")
        from_real, self.state.data_source = self.state.data_source != "demo", source
        if source != "demo" and not from_real:
            self.load_paper()  # Demo results do not count in the real-price account
        self.state.last_cycle.clear()
        self.state.last_seen_bar.clear()
        self.last_prices.clear()
        self.guardian_state.recent_signals.clear()  # stamped with the old source's clock
        self.guardian_state.day_key = datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")
        self.db.kv_set("data_source", source)
        if closed:
            self.toast("info", "Paper trades closed", f"{len(closed)} open paper trade(s) closed because the market data changed.")

    def clock(self) -> float:
        if self.state.data_source == "demo":
            return float(self.feed.markets[INSTRUMENTS[0]].candles[-1]["time"])
        return time.time()

    def equity(self) -> float:
        if self.state.execution == "mt5":
            acc = self.mt5.last_health.get("account") or {}
            if acc.get("equity") is not None:
                return float(acc["equity"])
        return self.paper.equity()

    def balance(self) -> float:
        if self.state.execution == "mt5":
            acc = self.mt5.last_health.get("account") or {}
            if acc.get("balance") is not None:
                return float(acc["balance"])
        return round(self.paper.balance, 2)

    def open_trade_count(self, strategy: str = "sweep") -> int:
        """Open trades of one strategy: each has its own limit."""
        if self.state.execution == "mt5":
            return len([p for p in self.state.mt5_sync.get("positions", []) if p.get("quantpilot")])
        return len([p for p in self.paper.positions.values() if p.strategy == strategy])

    def last_price(self, instrument: str) -> float:
        if self.state.data_source == "demo":
            return self.feed.last_price(instrument)
        feed = self.exchanges.get(self.state.data_source)
        seen = self.last_prices.get(instrument) or (feed.last_price(instrument) if feed else None)
        if seen:
            return seen
        # no real price yet: fall back to what open trades paid, never to a synthetic price
        return next((p.entry_price for p in self.paper.open_positions(instrument)), 0.0)

    def toast(self, level: str, title: str, message: str) -> None:
        self.hub.emit("toast", {"level": level, "title": title, "message": message})

    def on_trade_placed(self, ctx: CycleContext, *, venue: str, ticket: Optional[int], price: Optional[float], volume: Optional[float]) -> None:
        self.trades_taken += 1
        setup = ctx.setup
        assert setup is not None
        title = f"Trade placed on MT5 · Ticket #{ticket}" if venue == "mt5" else "Paper trade opened"
        self.hub.emit("trade_placed", {"venue": venue, "ticket": ticket, "price": price, "volume": volume,
                                       "instrument": ctx.instrument, "direction": setup.direction, "signal_id": setup.signal_id,
                                       "first": self.trades_taken == 1})
        self.toast("success", title, f"{setup.direction} {volume} {ctx.instrument} @ {price}")

    def mode_label(self) -> str:
        if self.state.execution == "mt5":
            return "MT5 DEMO" if self.mt5.account_mode() == "DEMO" else "MT5 LIVE"
        if self.broker():
            return self.broker().label.upper()
        return "DEMO" if self.state.data_source == "demo" else "PAPER"

    def kpis(self) -> dict:
        eq = self.equity()
        start = self.guardian_state.day_start_equity or eq
        account = self.state.execution
        # synthetic trades say nothing about a real-price account
        trades = self.db.account_trades(account, self.db.kv_get(f"first_row:{account}", 0)) if self.state.data_source != "demo" else self.db.trades(500)
        wins = [t for t in trades if (t["pnl"] or 0) > 0]
        dd = max(0.0, (start - eq) / start * 100) if start else 0.0
        open_risk = self.paper.open_risk() if self.state.execution != "mt5" else 0.0
        return {"equity": round(eq, 2), "balance": self.balance(), "today_pnl": round(eq - start, 2),
                "today_pnl_pct": round((eq - start) / start * 100, 3) if start else 0.0,
                "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0, "trades": len(trades),
                "open_risk": open_risk, "open_risk_pct": round(open_risk / eq * 100, 2) if eq else 0.0,
                "drawdown_pct": round(dd, 3), "dd_limit_pct": self.rules.daily_drawdown_kill_pct,
                "kill_switch": self.guardian_state.kill_switch}

    def positions(self) -> list[dict]:
        if self.state.execution == "mt5":
            return self.state.mt5_sync.get("positions", [])
        return [p.model_dump() for p in self.paper.open_positions()]


class Orchestrator:
    """Runs the agent pipeline, the demo replay, and the MT5 health/sync loops."""

    def __init__(self, services: Services) -> None:
        self.svc = services
        self._tasks: list[asyncio.Task] = []
        self._mt5_was_ok: Optional[bool] = None
        self._mt5_waiting = False  # MT5 prices are selected but the terminal is not reachable
        self._exchange_down: Optional[str] = None  # exchange currently failing

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        svc = self.svc
        if svc.mt5.available:
            ok = await asyncio.to_thread(svc.mt5.connect)
            health = await asyncio.to_thread(svc.mt5.health)
            if ok and not svc.settings.demo_mode and health.get("connected"):
                svc.state.data_source = "mt5"
        else:
            svc.mt5.health()
        saved = svc.db.kv_get("data_source")
        if not svc.exchanges:  # metals: MetaTrader prices, or synthetic ones only when chosen
            svc.state.data_source = "demo" if saved == "demo" else "mt5"
            if svc.state.data_source == "mt5":
                svc.load_paper()
                if not svc.mt5.connected:
                    svc.state.banner = MT5_WAITING
        elif saved != "demo" and svc.state.data_source != "mt5":  # synthetic prices only when chosen; otherwise real ones
            svc.state.data_source = saved if saved in EXCHANGES else "binance"
            account = svc.db.kv_get("execution")
            if account in svc.brokers:
                svc.state.execution = account
            svc.load_paper()
        if svc.state.data_source == "mt5" and svc.state.execution != "mt5" and svc.mt5.connected:
            svc.state.banner = "Prices come from MetaTrader 5, but trades go to the built-in paper account. Pick MetaTrader 5 in the account menu at the top to trade and see P/L on your MT5 account."
        self._reset_day(force=True)
        self._tasks = [asyncio.create_task(self._cycle_loop(), name="cycle"),
                       asyncio.create_task(self._broker_loop(), name="brokers"),
                       asyncio.create_task(self._mt5_health_loop(), name="mt5-health"),
                       asyncio.create_task(self._mt5_sync_loop(), name="mt5-sync")]
        log.info("Orchestrator started (data=%s exec=%s analyst=%s)", svc.state.data_source, svc.state.execution, svc.analyst.mode)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.to_thread(self.svc.mt5.shutdown)

    # ---------------------------------------------------------------- day handling
    def _reset_day(self, force: bool = False) -> None:
        svc = self.svc
        key = datetime.fromtimestamp(svc.clock(), tz=timezone.utc).strftime("%Y-%m-%d")
        gs = svc.guardian_state
        if force or key != gs.day_key:
            prev = gs.day_key
            gs.day_key = key
            gs.day_start_equity = svc.equity()
            if prev and not force:
                asyncio.get_running_loop().run_in_executor(None, self.write_review, prev)

    def write_review(self, day: str) -> str:
        svc = self.svc
        since = time.time() - 86400
        text = build_daily_review(svc.db.decisions_since(since), svc.db.trades_since(since), svc.analyst.client, svc.settings.anthropic_model)
        svc.db.save_review(day, text)
        svc.hub.emit("review", {"day": day, "text": text})
        return text

    # ---------------------------------------------------------------- pipeline
    def run_pipeline(self, instrument: str, pace: float = 0.0, levels_only: bool = False) -> CycleContext:
        """Run all seven agents in order for one instrument (blocking; call from a worker thread).

        ``levels_only`` stops after the Cartographer: used when the last close is too old to trade on.
        """
        svc = self.svc
        ctx = CycleContext(instrument=instrument, cycle_id=uuid.uuid4().hex[:8], services=svc)
        svc.hub.emit("cycle_start", {"instrument": instrument, "cycle_id": ctx.cycle_id})
        for agent in svc.agents:
            if ctx.halted and agent.name != "Chronicler":
                continue
            if agent.name == "Chronicler" and ctx.setup is None or levels_only and agent.name == "Hunter":
                break
            res = agent.run(ctx)
            svc.hub.emit("agent", {"instrument": instrument, "cycle_id": ctx.cycle_id, **res.model_dump()})
            if pace and ctx.setup is not None and agent.name != "Chronicler":
                time.sleep(pace)
        summary = {
            "instrument": instrument, "cycle_id": ctx.cycle_id, "outcome": ctx.outcome, "ts": time.time(),
            "setup": ctx.setup.model_dump() if ctx.setup else None,
            "decision": ctx.decision.model_dump() if ctx.decision else None,
            "checks": ctx.checks, "levels": [lv.model_dump() for lv in ctx.levels],
            "trace": [r.model_dump() for r in ctx.trace], "execution": ctx.execution,
        }
        if ctx.setup is not None or instrument not in svc.state.last_cycle:
            svc.state.last_cycle[instrument] = summary
        else:  # keep the last interesting setup but refresh levels
            svc.state.last_cycle[instrument]["levels"] = summary["levels"]
        svc.hub.emit("cycle_end", summary)
        if ctx.outcome == "vetoed":
            veto = next((r for r in ctx.trace if r.status == AgentStatus.VETO), None)
            svc.toast("warning", f"AEGIS veto · {instrument}", veto.summary[:180] if veto else "Vetoed")
        return ctx

    def _handle_paper_events(self, instrument: str, events: list[dict]) -> None:
        svc = self.svc
        for ev in events:
            pos = ev["position"]
            if ev["type"] in ("sl", "stop", "tp2"):
                svc.record_trade(pos)
                if pos["venue"] == "paper" and ev.get("log", True):
                    svc.log_order("paper", "filled", f"{pos['close_reason']} · result ${pos['realized_pnl']:,.2f}", pos["instrument"],
                                  "SELL" if pos["direction"] == "LONG" else "BUY", pos["initial_volume"], pos["exit_price"])
            svc.hub.emit("position_event", {"instrument": instrument, **ev})
            title = {"tp1": "TP1 hit · 50% closed", "tp2": "TP2 hit · trade closed", "be": "Stop moved to break-even",
                     "sl": "Stop loss hit", "stop": ev.get("reason", "Stopped")}[ev["type"]]
            level = "success" if ev["type"] in ("tp1", "tp2") else ("info" if ev["type"] in ("be", "stop") else "error")
            svc.toast(level, title, f"{pos['instrument']} {pos['direction']} · realized ${pos['realized_pnl']:,.2f}")

    def _manage_trend(self, instrument: str, bar: dict) -> None:
        """Once per closed day, move a trend trade's stop up or sell when the trend is over (blocking)."""
        svc = self.svc
        closed_day = (bar["time"] + BAR) // DAY * DAY - DAY
        for pos in svc.paper.open_positions(instrument):
            if pos.strategy != "trend" or pos.managed_day >= closed_day:
                continue
            days = svc.exchanges[svc.state.data_source].daily(instrument)
            i = next((k for k, d in enumerate(days) if d["time"] == closed_day), None)
            if i is None:
                continue  # not published yet: the next 5M candle tries again
            stop = next_stop(pos, days, i, atr_series(days)[i], svc.params_for(instrument))
            pos.managed_day = closed_day
            if stop is not None:
                pos.stop_loss = stop
                continue
            pos.exit_reason = "Trend ended"
            if pos.venue == "paper":
                self._exit(pos, bar)

    def _exit(self, pos: Position, bar: dict) -> None:
        """Close a trade the desk wants out of. If the broker does not sell, the next 5M candle tries again (blocking)."""
        reason = pos.exit_reason or "Closed"
        try:
            if self.svc.close_position(pos, bar["close"], reason, float(bar["time"])):
                self._handle_paper_events(pos.instrument, [{"type": "sl" if reason == "Stop loss" else "stop", "position": pos.model_dump(), "reason": reason, "log": False}])
        except BrokerError as exc:
            self.svc.toast("error", f"{pos.instrument} not sold yet", f"{exc} Trying again at the next 5-minute close.")

    def broadcast_market(self, candles: dict[str, dict]) -> None:
        svc = self.svc
        for inst, c in candles.items():
            svc.last_prices[inst] = float(c["close"])
        svc.hub.emit("market", {
            "candles": candles, "kpis": svc.kpis(), "positions": svc.positions(),
            "equity_point": {"time": int(svc.clock()), "equity": svc.equity()},
            "session": session_info(datetime.fromtimestamp(svc.clock(), tz=timezone.utc)),
            "mode": svc.mode_label(),
        })

    async def _cycle_loop(self) -> None:
        svc = self.svc
        while True:
            try:
                if svc.state.paused:
                    await asyncio.sleep(0.5)
                    continue
                if svc.state.data_source == "demo":
                    new = svc.feed.advance()
                    self._reset_day()
                    for inst, candle in new.items():
                        self._handle_paper_events(inst, svc.paper.on_candle(inst, candle))
                    self.broadcast_market(new)
                    for inst in INSTRUMENTS:
                        if svc.state.data_source != "demo":
                            break
                        await asyncio.to_thread(self.run_pipeline, inst, 0.35)
                    svc.state.cycles += 1
                    await asyncio.sleep(svc.settings.demo_cycle_seconds)
                elif svc.state.data_source in EXCHANGES:
                    await self._exchange_cycle(svc.state.data_source)
                    await asyncio.sleep(2.0)
                else:
                    await self._mt5_cycle()
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the desk alive
                log.exception("cycle loop error")
                svc.toast("error", "Cycle error", "An internal error occurred; the desk will retry automatically.")
                await asyncio.sleep(3)

    async def _mt5_cycle(self) -> None:
        svc = self.svc
        if not svc.mt5.connected:
            if self._mt5_waiting:
                return  # the health loop keeps trying to reconnect
            self._mt5_waiting, svc.state.execution, svc.state.banner = True, "paper", MT5_WAITING
            svc.hub.emit("mode", {"mode": svc.mode_label(), "data_source": "mt5", "execution": "paper", "instruments": list(svc.instruments()),
                                  "accounts": svc.accounts(), "strategies": {i: svc.strategy_for(i) for i in svc.instruments()}})
            svc.hub.emit("banner", {"text": svc.state.banner})
            svc.toast("error", "MT5 disconnected", "Metal prices are paused. Open MetaTrader 5 to reconnect.")
            return
        if self._mt5_waiting:
            self._mt5_waiting, svc.state.banner = False, None
            svc.hub.emit("banner", {"text": None})
        new: dict[str, list[dict]] = {}
        for inst in svc.instruments():
            bars = await asyncio.to_thread(svc.mt5.rates, inst, "M5", 3)
            if not bars:
                continue
            seen = svc.state.last_seen_bar.get(inst) or svc.paper_seen.get(inst)
            if seen and bars[0]["time"] > seen + BAR:  # restarted or paused: stops must still see every candle since
                bars = await asyncio.to_thread(svc.mt5.rates, inst, "M5", MT5_CATCH_UP) or bars
            fresh = [b for b in bars if b["time"] > seen] if seen else bars[-1:]
            if fresh:
                new[inst] = fresh
        if svc.state.data_source != "mt5":
            return  # switched away while loading
        self._reset_day()
        for inst, fresh in new.items():
            svc.state.last_seen_bar[inst] = fresh[-1]["time"]
            svc.paper_seen.pop(inst, None)
            if svc.state.execution == "paper":
                for bar in fresh:
                    self._handle_paper_events(inst, svc.paper.on_candle(inst, bar))
        if new:
            self.broadcast_market({inst: fresh[-1] for inst, fresh in new.items()})
            for inst, fresh in new.items():
                stale = time.time() - (fresh[-1]["time"] + BAR) > BAR  # market closed: map levels, open nothing
                await asyncio.to_thread(self.run_pipeline, inst, 0.0, stale)
            if svc.state.execution == "paper":
                svc.save_paper()
            svc.state.cycles += 1

    async def _exchange_cycle(self, source: str) -> None:
        """Poll one exchange and run the desk on every coin whose 5M candle just closed."""
        svc = self.svc
        feed = svc.exchanges[source]

        async def load(inst: str) -> tuple[str, list[dict], Optional[str]]:
            try:
                return inst, await asyncio.to_thread(feed.rates, inst), None
            except ExchangeError as exc:
                return inst, [], str(exc)

        self._reset_day()
        errors: list[str] = []
        for done in asyncio.as_completed([load(i) for i in feed.instruments]):
            inst, bars, error = await done
            if svc.state.data_source != source:
                continue  # switched away while loading
            if error:
                errors.append(error)
                continue
            seen = svc.state.last_seen_bar.get(inst)
            fresh = [b for b in bars if b["time"] > seen] if seen else bars[-1:]
            resume = svc.paper_seen.get(inst)
            if resume and fresh and svc.paper.open_positions(inst):  # restarted with this trade open: apply every candle since
                try:
                    older = await asyncio.to_thread(feed.between, inst, resume + BAR, bars[0]["time"]) if bars[0]["time"] > resume + BAR else []
                except ExchangeError as exc:
                    errors.append(str(exc))
                    continue
                if svc.state.data_source != source:
                    continue
                fresh = older + [b for b in bars if b["time"] > resume] or fresh
            if not fresh:
                continue
            svc.state.last_seen_bar[inst] = fresh[-1]["time"]
            svc.paper_seen.pop(inst, None)
            for bar in fresh:  # after an outage, stops and targets still see every candle
                self._handle_paper_events(inst, svc.paper.on_candle(inst, bar))
                if svc.paper.open_positions(inst):
                    try:
                        await asyncio.to_thread(self._manage_trend, inst, bar)
                    except ExchangeError as exc:
                        log.warning("daily candles for %s: %s", inst, exc)  # the next 5M candle tries again
            for pos in svc.paper.open_positions(inst):
                if pos.venue != "paper" and pos.exit_reason:
                    await asyncio.to_thread(self._exit, pos, fresh[-1])
            self.broadcast_market({inst: fresh[-1]})
            stale = time.time() - (fresh[-1]["time"] + BAR) > 60
            await asyncio.to_thread(self.run_pipeline, inst, 0.0, stale)
            svc.save_paper()
            svc.state.cycles += 1
        if svc.state.data_source != source:
            return
        was_down = self._exchange_down == source
        if errors and not was_down:
            svc.state.banner = f"{errors[0]} Retrying; no new trades on the affected coins until it does."
            svc.toast("error", f"{feed.label} prices unavailable", errors[0])
        elif was_down and not errors:
            svc.state.banner = None
            svc.toast("success", f"{feed.label} prices restored", "Live prices are updating again.")
        if bool(errors) != was_down:
            svc.hub.emit("banner", {"text": svc.state.banner})
        self._exchange_down = source if errors else None
        if errors:
            await asyncio.sleep(8)

    async def _broker_loop(self) -> None:
        """Keep the connection status of every broker account current."""
        svc, was = self.svc, None
        while True:
            try:
                await asyncio.gather(*(asyncio.to_thread(b.check) for b in svc.brokers.values() if b.configured))
                now = {b.id: b.last["connected"] for b in svc.brokers.values() if b.configured}
                for id_, ok in now.items():
                    if was is None or was.get(id_) != ok:
                        svc.log_order(id_, "connected" if ok else "disconnected", svc.brokers[id_].last["message"])
                was = now
                svc.hub.emit("accounts", svc.accounts())
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("broker loop error")
            await asyncio.sleep(30)

    async def _mt5_health_loop(self) -> None:
        svc = self.svc
        while True:
            try:
                h = await asyncio.to_thread(svc.mt5.health)
                ok = bool(h.get("connected")) and not h["issues"]
                if self._mt5_was_ok is not None and ok != self._mt5_was_ok and svc.mt5.available:
                    if ok:
                        svc.toast("success", "MT5 ready", f"Connected to {(h.get('account') or {}).get('server', 'terminal')}.")
                    elif h["issues"]:
                        svc.toast("error", "MT5 check failed", h["issues"][0]["fix"])
                self._mt5_was_ok = ok
                svc.hub.emit("mt5_status", {**h, "mode": svc.mode_label()})
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("mt5 health loop error")
            await asyncio.sleep(10)

    def _save_mt5_trades(self, snap: dict) -> None:
        """Keep this bot's closed MT5 trades in the journal (same id each time, so repeats change nothing)."""
        deals = snap.get("deals", [])
        opened = {d["position_id"]: d for d in deals if d["entry"] == "IN"}
        for d in deals:
            if d["entry"] not in ("OUT", "OUT_BY", "INOUT") or not d.get("quantpilot"):
                continue
            first = opened.get(d["position_id"])
            self.svc.db.record_trade({
                "id": f"mt5-{d['ticket']}", "signal_id": str(d["position_id"]), "instrument": d["symbol"],
                "direction": "SHORT" if d["type"] == "BUY" else "LONG", "venue": "mt5", "ticket": d["position_id"],
                "initial_volume": d["volume"], "entry_price": first["price"] if first else d["price"], "exit_price": d["price"],
                "realized_pnl": d["profit"], "opened_at": first["time"] if first else d["time"], "closed_at": d["time"],
                "close_reason": d.get("comment") or "Closed on MT5"})

    async def _mt5_sync_loop(self) -> None:
        svc = self.svc
        while True:
            try:
                if svc.mt5.connected:
                    if svc.state.execution == "mt5":
                        events = await asyncio.to_thread(svc.mt5.manage_positions)
                        for ev in events:
                            svc.toast("success" if ev["type"] == "tp1" else "info",
                                      "TP1 · 50% closed on MT5" if ev["type"] == "tp1" else "MT5 stop moved to break-even",
                                      f"Ticket #{ev['ticket']}")
                    snap = await asyncio.to_thread(svc.mt5.sync)
                    svc.state.mt5_sync = snap
                    self._save_mt5_trades(snap)
                    svc.hub.emit("mt5_sync", snap)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("mt5 sync loop error")
            await asyncio.sleep(2)

    # ---------------------------------------------------------------- actions
    def engage_kill_switch(self, engaged: bool, close_all: bool) -> dict:
        svc = self.svc
        svc.guardian_state.kill_switch = engaged
        closed: list[Any] = []
        if engaged and close_all:
            closed += svc.close_paper("Kill switch")
            if svc.mt5.connected:
                closed += [r.ticket for r in svc.mt5.close_all_magic()]
        svc.hub.emit("kill_switch", {"engaged": engaged, "closed": closed})
        svc.toast("error" if engaged else "success", "KILL SWITCH ENGAGED" if engaged else "Kill switch released",
                  f"New orders blocked.{f' Closed {len(closed)} position(s).' if closed else ''}" if engaged else "AEGIS will accept new signals again.")
        return {"ok": True, "engaged": engaged, "closed": closed}


__all__ = ["Services", "Orchestrator", "RuntimeState", "PIPELINE_ORDER"]
