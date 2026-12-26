"""Cartographer: maps liquidity pools (PDH/PDL, Asian range, 4H swings, equal highs/lows)."""
from __future__ import annotations

from ..core.indicators import fmt_price
from ..core.models import AgentResult, AgentStatus, LiquidityLevel
from ..core.strategy import map_liquidity
from ..core.trend import channel, ready
from .base import Agent, CycleContext


class CartographerAgent(Agent):
    name = "Cartographer"
    role = "Liquidity Mapper"

    def _run(self, ctx: CycleContext) -> AgentResult:
        if ctx.services.strategy_for(ctx.instrument) == "trend":
            return self._trend(ctx)
        df5 = ctx.frames["5M"]
        # map from history that excludes the live sweep window so the sweep cannot redefine its own level
        params = ctx.services.params_for(ctx.instrument)
        hist = df5.iloc[-864:-(params.confirm_candles + 1)]
        ctx.levels = map_liquidity(hist, ctx.instrument, params)
        price = float(df5["close"].iloc[-1])
        above = [lv for lv in ctx.levels if lv.price > price]
        below = [lv for lv in ctx.levels if lv.price < price]
        nearest = []
        if above:
            up = min(above, key=lambda x: x.price)
            nearest.append(f"{up.name} {fmt_price(ctx.instrument, up.price)} above")
        if below:
            down = max(below, key=lambda x: x.price)
            nearest.append(f"{down.name} {fmt_price(ctx.instrument, down.price)} below")
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=1.0,
            summary=f"{len(ctx.levels)} liquidity pools mapped. " + " · ".join(nearest),
            data={"levels": [lv.model_dump() for lv in ctx.levels]},
        )

    def _trend(self, ctx: CycleContext) -> AgentResult:
        """The two prices the daily trend waits for: the 20-day high to buy, the 20-day low to give up."""
        params, n = ctx.services.params_for(ctx.instrument), len(ctx.days)
        if not ready(n, params):
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary=f"Only {n} days of {ctx.instrument} prices: too few for the daily trend.")
        top, bottom = channel(ctx.days, n, params.trend_days)
        ctx.levels = [LiquidityLevel(name=f"HIGH_{params.trend_days}D", price=top, side="high"),
                      LiquidityLevel(name=f"LOW_{params.trend_days}D", price=bottom, side="low")]
        away = (top / float(ctx.frames["5M"]["close"].iloc[-1]) - 1) * 100
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"{params.trend_days}-day high {fmt_price(ctx.instrument, top)} ({away:+.1f}% away) · low {fmt_price(ctx.instrument, bottom)}",
                           data={"levels": [lv.model_dump() for lv in ctx.levels]})
