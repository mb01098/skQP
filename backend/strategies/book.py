"""One plug-in's simulated account: sizing, costs, limits and exits. Live paper and backtest share it."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from ..core.indicators import SPECS
from ..core.models import Position
from ..core.paper_engine import PaperEngine
from ..core.risk import normalize_volume
from ..core.trend import coin_spec
from .base import BAR, Options, Signal


class Book:
    def __init__(self, strategy: str, balance: float) -> None:
        self.strategy = strategy
        self.engine = PaperEngine(balance)
        self.day, self.day_start, self.trades_today = "", balance, 0
        self.used: list[str] = []  # signals already traded

    # ---------------------------------------------------------------- costs
    @staticmethod
    def slip(price: float, spread: float, o: Options) -> float:
        """Distance between the quoted price and the fill: half the spread plus slippage."""
        return max(spread, price * o.min_spread_pct / 100) / 2 + price * o.slippage_pct / 100

    def roll_day(self, ts: float) -> None:
        day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        if day != self.day:
            self.day, self.day_start, self.trades_today = day, self.engine.equity(), 0

    def blocked(self, coin: str, o: Options) -> Optional[str]:
        """Why no new trade may be opened in ``coin``."""
        eng = self.engine
        if eng.open_positions(coin):
            return f"Already holding {coin}"  # never add to a trade
        if len(eng.positions) >= o.max_open:
            return "Max open trades"
        if self.trades_today >= o.max_trades_day:
            return "Max trades today"
        if self.day_start - eng.equity() >= self.day_start * o.max_daily_loss_pct / 100:
            return "Daily loss limit"
        return None

    # ---------------------------------------------------------------- orders
    def enter(self, coin: str, sig: Signal, price: float, spread: float, fee_pct: float, ts: float, o: Options) -> tuple[Optional[Position], str]:
        """Buy at ``price`` plus costs. Returns the trade, or None and the limit that stopped it."""
        self.roll_day(ts)
        key = f"{coin}-{sig.key}"
        why = "Signal already traded" if key in self.used else self.blocked(coin, o)
        if why:
            return None, why
        digits, spec, fee = SPECS[coin].digits, coin_spec(coin), fee_pct / 100
        entry = round(price + self.slip(price, spread, o), digits)
        stop, target = round(sig.stop, digits), round(sig.target, digits)
        if not 0 < stop < price or not entry < target:
            return None, "Price already passed the stop or target"
        stop_fill, target_fill = round(stop - self.slip(stop, spread, o), digits), round(target - self.slip(target, spread, o), digits)
        risk = entry - stop_fill + fee * (entry + stop_fill)  # per coin, all costs included
        reward = target_fill - entry - fee * (entry + target_fill)
        if reward < o.min_rr * risk:
            return None, "Reward:risk after costs"
        eng = self.engine
        equity = eng.equity()
        cash = min(eng.balance, equity) - sum(p.entry_price * p.volume for p in eng.positions.values())
        qty = min(equity * o.risk_pct / 100 / risk, max(0.0, cash) / (entry * (1 + fee)))
        volume = normalize_volume(qty, spec.volume_min, spec.volume_step, spec.volume_max)
        if volume <= 0:
            return None, "Position size"
        pos = eng.open(signal_id=f"{self.strategy}-{key}", instrument=coin, direction="LONG", volume=volume, price=entry, sl=stop, tp1=target, tp2=target,
                       ts=ts, fee_pct=fee_pct, strategy=self.strategy)
        self.trades_today += 1
        self.used = [*self.used[-499:], key]
        return pos, f"reward:risk 1:{reward / risk:.2f} after costs"

    def close(self, pos: Position, price: float, spread: float, reason: str, ts: float, o: Options) -> None:
        self.engine._close(pos, round(price - self.slip(price, spread, o), SPECS[pos.instrument].digits), reason, ts)

    def on_bar(self, coin: str, bar: dict, spread: float, o: Options) -> list[Position]:
        """Apply one closed 5M candle. When a candle holds both stop and target, the stop counts. Returns closed trades."""
        closed = []
        for pos in self.engine.open_positions(coin):
            end = bar["time"] + BAR
            if bar["time"] < pos.opened_at:
                continue  # closed before the trade existed
            if bar["low"] <= pos.stop_loss:
                self.close(pos, min(bar["open"], pos.stop_loss), spread, "Stop loss", end, o)  # a gap fills at the open
            elif bar["high"] >= pos.take_profit_1:
                self.close(pos, pos.take_profit_1, spread, "Target", end, o)
            elif end - pos.opened_at >= o.max_hold_hours * 3600:
                self.close(pos, bar["close"], spread, "Time limit", end, o)
            else:
                pos.unrealized_pnl = round(self.engine._pnl(pos, bar["close"], pos.volume), 2)
                continue
            closed.append(pos)
        return closed

    # ---------------------------------------------------------------- storage
    def dump(self) -> dict:
        return {"balance": self.engine.balance, "positions": [p.model_dump() for p in self.engine.open_positions()], "day": self.day,
                "day_start": self.day_start, "trades_today": self.trades_today, "used": self.used}

    def load(self, d: dict) -> None:
        self.engine.balance = float(d["balance"])
        self.engine.positions = {p["id"]: Position(**p) for p in d["positions"]}
        self.day, self.day_start, self.trades_today, self.used = d["day"], float(d["day_start"]), int(d["trades_today"]), list(d["used"])
