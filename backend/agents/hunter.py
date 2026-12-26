"""Hunter: rule-based sweep + displacement detection with exact trade numbers."""
from __future__ import annotations

from ..core.indicators import fmt_price, session_for
from ..core.models import AgentResult, AgentStatus
from ..core.strategy import detect_latest
from ..core.trend import DAY, LATEST_ENTRY_S, atr_series, trend_setup
from .base import Agent, CycleContext


class HunterAgent(Agent):
    name = "Hunter"
    role = "Sweep Detector"

    def _run(self, ctx: CycleContext) -> AgentResult:
        if ctx.services.strategy_for(ctx.instrument) == "trend":
            return self._trend(ctx)
        setups = detect_latest(ctx.frames["5M"], ctx.instrument, ctx.levels, ctx.services.params_for(ctx.instrument))
        ctx.setups = setups
        if not setups:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Scanning: no sweep + displacement on the last close.")
        best = max(setups, key=lambda s: (s.level.strength, s.displacement_ratio))
        ctx.setup = best
        unit = "pips" if best.extension_unit == "pips" else "%"
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=min(1.0, best.displacement_ratio / 3),
            summary=(f"{best.direction} candidate: {best.level.name} {fmt_price(ctx.instrument, best.level.price)} swept by "
                     f"{best.extension_depth:g}{unit}, displacement {best.displacement_ratio:.2f}x avg body."),
            data={"setup": best.model_dump(), "candidates": len(setups)},
        )

    def _trend(self, ctx: CycleContext) -> AgentResult:
        svc, last = ctx.services, ctx.candles[-1]

        def skip(why: str) -> AgentResult:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary=why)

        if svc.paper.open_positions(ctx.instrument):
            return skip(f"Holding {ctx.instrument}: the stop follows the price at each daily close.")
        if not svc.symbol_enabled(ctx.instrument):
            return skip(f"{ctx.instrument} is switched off in Strategy.")
        i, now = len(ctx.days) - 1, last["time"] + 300
        since_close = now - (ctx.days[i]["time"] + DAY)
        if not 0 <= since_close < DAY:
            return skip("Waiting for the latest daily candle.")
        setup = trend_setup(ctx.instrument, ctx.days, i, atr_series(ctx.days)[i], last["close"], int(last["time"]), session_for(now),
                            svc.params_for(ctx.instrument))
        if setup is None:
            return skip(f"Waiting: the last daily close was not above {ctx.levels[0].name}.")
        if svc.db.signal_decided(setup.signal_id):
            return skip("Today's signal was already handled.")
        if since_close > LATEST_ENTRY_S:
            return skip("Today's breakout is more than 12 hours old: too late to buy.")
        ctx.setups, ctx.setup = [setup], setup
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=1.0,
            summary=(f"LONG candidate: daily close {setup.extension_depth:g}% above {setup.level.name} "
                     f"{fmt_price(ctx.instrument, setup.level.price)}, stop {fmt_price(ctx.instrument, setup.stop_loss)}."),
            data={"setup": setup.model_dump(), "candidates": 1},
        )
