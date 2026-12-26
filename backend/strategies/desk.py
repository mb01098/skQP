"""Runs one plug-in strategy on live prices with simulated money.

There is no broker code here on purpose: a plug-in cannot place a real or test-server order. Its account, trades and
log lines carry the strategy's id, so they never mix with the daily trend's.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from ..config import EXCHANGE_FEE_PCT
from ..core.exchange import BAR, DAY, ExchangeFeed
from ..core.models import AgentResult, AgentStatus, LiquidityLevel, Position, Setup
from ..core.indicators import session_for
from .base import Signal, Strategy, clean
from .book import Book
from .universe import Universe

log = logging.getLogger("quantpilot.strategies")
LATEST_ENTRY_S = 240  # an older close is not traded: its price is gone


class StrategyDesk:
    def __init__(self, svc: Any, strategy: Strategy) -> None:
        self.svc, self.strategy, self.id = svc, strategy, strategy.id
        self.options, errors = strategy.options.updated(svc.db.kv_get(f"strategy_options:{self.id}", {}) or {})
        if errors:
            log.warning("[%s] saved settings ignored: %s", self.id, " ".join(errors))
        self.universe = Universe.load()
        self.book = Book(self.id, svc.settings.starting_balance)
        self.source, self.seen = "", {}  # price source of the open trades; last 5M candle applied per coin
        self.last_reason: dict[str, str] = {}
        self._bars: dict[tuple[str, str], list[dict]] = {}
        saved = svc.db.kv_get(f"strategy_account:{self.id}")
        if saved:
            self.book.load(saved)
            self.source, self.seen = saved["source"], {k: int(v) for k, v in saved["seen"].items()}

    def save(self) -> None:
        held = {p.instrument for p in self.positions()}
        self.svc.db.kv_set(f"strategy_account:{self.id}", {**self.book.dump(), "source": self.source, "seen": {k: v for k, v in self.seen.items() if k in held}})

    def positions(self, coin: Optional[str] = None) -> list[Position]:
        return self.book.engine.open_positions(coin)

    def wants(self, coin: str) -> bool:
        """Selected for this coin, or still holding it after another strategy was selected."""
        return self.svc.strategy_for(coin) == self.id or bool(self.positions(coin))

    def set_options(self, values: dict) -> list[str]:
        new, errors = self.strategy.options.updated(values)
        if not errors:
            self.options = new
            self.svc.db.kv_set(f"strategy_options:{self.id}", {k: v for k, v in new.to_dict().items() if v != getattr(self.strategy.options, k)})
        return errors

    def info(self) -> dict:
        eng, rows = self.book.engine, self.svc.db.account_trades(self.id, 0)
        return {"id": self.id, "label": self.strategy.label, "description": self.strategy.description, "builtin": False, "mode": "paper only",
                "options": self.options.describe(),
                "account": {"equity": eng.equity(), "balance": round(eng.balance, 2), "open": len(eng.positions), "trades": len(rows),
                            "wins": sum((r["pnl"] or 0) > 0 for r in rows), "pnl": round(sum(r["pnl"] or 0 for r in rows), 2), "trades_today": self.book.trades_today}}

    # ---------------------------------------------------------------- live
    def _history(self, coin: str, feed: ExchangeFeed, now: float) -> list[dict]:
        """Closed 5M candles covering the warm-up and everything since the last one applied."""
        key, new = (feed.name, coin), feed.rates(coin)
        bars = self._bars.get(key, [])
        if not bars or (new and new[0]["time"] > bars[-1]["time"] + BAR):
            start = min(int(now) // BAR * BAR - self.strategy.warmup_days * DAY, self.seen.get(coin, int(now)))
            bars = feed.between(coin, start, int(now) // BAR * BAR + BAR)
        bars = clean(bars + new)
        keep = min(self.seen.get(coin, now), now - (self.strategy.warmup_days + 1) * DAY)
        self._bars[key] = bars = [b for b in bars if b["time"] >= keep]
        return bars

    def step(self, coin: str, feed: ExchangeFeed) -> None:
        """One closed 5M candle of one coin: exits first, then a new signal (blocking)."""
        now, svc = time.time(), self.svc
        bars = self._history(coin, feed, now)
        if not bars:
            return
        spread, since = feed.spread(coin), self.seen.get(coin)
        with svc.trade_lock:
            if svc.state.data_source != feed.name:
                return
            for bar in [b for b in bars if b["time"] > since] if since else bars[-1:]:
                self.book.roll_day(bar["time"] + BAR)
                for pos in self.book.on_bar(coin, bar, spread, self.options):
                    self._closed(pos)
            self.seen[coin], self.source = bars[-1]["time"], feed.name
            self.save()
        if svc.strategy_for(coin) != self.id:
            return
        t = bars[-1]["time"] + BAR
        if t % self.strategy.step:
            return
        sig: Any = self._gate(coin, t, now)
        if sig is None:
            sig = self.strategy.signal(self.strategy.prepare(bars, self.options), t, self.options)
        if isinstance(sig, str):
            self._report(coin, None, "skipped", sig)
            return
        with svc.trade_lock:
            if svc.state.data_source != feed.name or svc.strategy_for(coin) != self.id or svc.guardian_state.kill_switch:
                return
            pos, why = self.book.enter(coin, sig, bars[-1]["close"], spread, EXCHANGE_FEE_PCT.get(feed.name, 0.0), float(t), self.options)
            self.save()
        self._report(coin, sig, "taken" if pos else "vetoed", f"{sig.reason}; {why}" if pos else f"{why}: {sig.reason}", pos)

    def _gate(self, coin: str, t: int, now: float) -> Optional[str]:
        """Reasons not to look for a signal at all."""
        svc = self.svc
        if now - t > LATEST_ENTRY_S:
            return "The last close is too old to trade on."
        if svc.guardian_state.kill_switch:
            return "Kill switch engaged."
        if svc.state.execution != "paper":
            return "Paper only: select the built-in paper account."
        if not svc.symbol_enabled(coin):
            return f"{coin} is switched off in Strategy."
        if not self.universe.allows(coin, t):
            return f"{coin} is not in the coin list."
        return self.book.blocked(coin, self.options)

    # ---------------------------------------------------------------- closing by hand, kill switch, other prices
    def close(self, pos_id: str, reason: str) -> Optional[Position]:
        with self.svc.trade_lock:
            pos = self.book.engine.positions.get(pos_id)
            if pos is None:
                return None
            price = self.svc.last_prices.get(pos.instrument) or pos.entry_price + pos.unrealized_pnl / pos.volume
            self.book.close(pos, price, 0.0, reason, time.time(), self.options)
            self._closed(pos)
            self.save()
            return pos

    def close_all(self, reason: str) -> list[str]:
        return [p.id for p in self.positions() if self.close(p.id, reason)]

    # ---------------------------------------------------------------- logs
    def _closed(self, pos: Position) -> None:
        svc = self.svc
        svc.db.record_trade({**pos.model_dump(), "venue": self.id})  # the journal shows the strategy as the account
        text = f"{pos.close_reason} · result ${pos.realized_pnl:,.2f}"
        log.info("[%s] SELL %g %s @ %s: %s", self.id, pos.initial_volume, pos.instrument, pos.exit_price, text)
        svc.log_order(self.id, "filled", text, pos.instrument, "SELL", pos.initial_volume, pos.exit_price)
        svc.hub.emit("position_event", {"instrument": pos.instrument, "type": "tp2" if pos.close_reason == "Target" else "stop", "position": pos.model_dump()})
        svc.toast("success" if pos.realized_pnl > 0 else "info", f"{self.strategy.label}: {pos.close_reason}", f"{pos.instrument} · ${pos.realized_pnl:,.2f}")

    def _report(self, coin: str, sig: Optional[Signal], outcome: str, text: str, pos: Optional[Position] = None) -> None:
        """Show the decision in the UI; journal and log real signals."""
        svc, setup = self.svc, None
        status = {"taken": AgentStatus.OK, "vetoed": AgentStatus.VETO}.get(outcome, AgentStatus.SKIP)
        res = AgentResult(agent="Executioner" if pos else "Guardian" if sig else "Hunter", status=status, summary=f"{coin} · {self.strategy.label}: {text}",
                          data={"strategy": self.id})
        if sig or text != self.last_reason.get(coin):
            svc.hub.emit("agent", {"instrument": coin, "cycle_id": self.id, **res.model_dump()})
        self.last_reason[coin] = text
        cycle = svc.state.last_cycle.get(coin)
        if sig:
            log.info("[%s] %s %s: %s", self.id, outcome, coin, text)
            t = self.seen[coin]
            entry = pos.entry_price if pos else sig.price
            level = LiquidityLevel(name=sig.level_name, price=sig.level, side="low")
            setup = Setup(strategy=self.id, signal_id=f"{self.id}-{coin}-{sig.key}", instrument=coin, direction="LONG", level=level, sweep_time=t, confirm_time=t,
                          sweep_extreme=sig.stop, extension_depth=0.0, extension_unit="pct", displacement_ratio=0.0, volume_spike=False, entry_price=entry,
                          stop_loss=sig.stop, take_profit_1=sig.target, take_profit_2=sig.target, session=session_for(t),
                          risk_reward_ratio=round((sig.target - entry) / (entry - sig.stop), 2))
            svc.db.log_decision(coin, setup.signal_id, outcome, f"[{self.id}] {text}", [res.model_dump()])
            if pos:
                svc.log_order(self.id, "filled", f"Bought: {text}", coin, "BUY", pos.volume, pos.entry_price)
                svc.toast("success", f"{self.strategy.label}: paper trade opened", f"LONG {pos.volume} {coin} @ {pos.entry_price}")
        elif cycle and cycle["cycle_id"] == self.id and cycle["setup"]:
            return  # keep showing this strategy's last signal
        svc.state.last_cycle[coin] = {
            "instrument": coin, "cycle_id": self.id, "outcome": outcome, "ts": time.time(), "setup": setup.model_dump() if setup else None, "decision": None,
            "checks": [], "levels": [setup.level.model_dump()] if setup else [], "trace": [res.model_dump()],
            "execution": {"venue": self.id, "position": pos.model_dump()} if pos else None}
        svc.hub.emit("cycle_end", svc.state.last_cycle[coin])
