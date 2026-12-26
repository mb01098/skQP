"""Risk Guardian (AEGIS): hard-coded vetoes and automatic lot sizing. Its veto is final."""
from __future__ import annotations

from datetime import datetime, timezone

from ..config import EXCHANGE_FEE_PCT
from ..core.indicators import SPECS
from ..core.models import AgentResult, AgentStatus
from ..core.risk import evaluate
from ..core.trend import coin_spec, free_cash
from .base import Agent, CycleContext


class GuardianAgent(Agent):
    name = "Guardian"
    role = "AEGIS Risk"

    def _run(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        setup, decision = ctx.setup, ctx.decision
        assert setup is not None and decision is not None
        plan = decision.trade_plan
        hour = datetime.fromtimestamp(setup.confirm_time, tz=timezone.utc).hour
        spec = SPECS[ctx.instrument]
        on_mt5 = svc.state.execution == "mt5"  # broker lots only for broker orders; the paper account uses the app's own lot sizes
        if on_mt5 and svc.mt5.connected:
            snap = svc.mt5.symbol_snapshot(ctx.instrument)
            if snap:
                spec = spec.__class__(**{**spec.__dict__, "volume_min": snap["volume_min"], "volume_step": snap["volume_step"],
                                         "volume_max": snap["volume_max"], "contract_size": snap["contract_size"]})
        trend = setup.strategy == "trend"
        if trend:
            spec = coin_spec(ctx.instrument)
        checks, vol, risk_amt = evaluate(
            svc.rules_for(ctx.instrument), svc.guardian_state,
            instrument=ctx.instrument, direction=setup.direction, entry=plan.entry_price, stop=plan.stop_loss,
            tp1=plan.take_profit_1, confidence=decision.confidence_score, session=setup.session,
            spread_points=ctx.spread_points, equity=ctx.equity, open_trades=svc.open_trade_count(setup.strategy),
            signal_id=setup.signal_id, level_key=f"{ctx.instrument}:{setup.level.name}", candle_hour_utc=hour,
            analyst_bias=decision.bias, spec=spec, tick_value=ctx.tick_value if on_mt5 else None, tick_size=ctx.tick_size if on_mt5 else None,
            now=svc.clock(), fee_pct=EXCHANGE_FEE_PCT.get(ctx.source, 0.0), enabled=svc.symbol_enabled(ctx.instrument), trend=trend, cash=free_cash(svc.paper, ctx.equity) if trend else None,
        )
        ctx.checks = [c.__dict__ for c in checks]
        ctx.volume, ctx.risk_amount = vol, risk_amt
        failed = [c for c in checks if not c.passed]
        svc.guardian_state.processed_ids.add(setup.signal_id)
        if failed:
            ctx.halted = True
            ctx.outcome = "vetoed"
            reasons = "; ".join(f"{c.name}: {c.detail}" for c in failed)
            return AgentResult(agent=self.name, status=AgentStatus.VETO, confidence=0.0,
                               summary=f"VETO: {reasons}", data={"checks": ctx.checks, "volume": vol})
        ctx.approved = True
        svc.guardian_state.recent_signals[f"{ctx.instrument}:{setup.level.name}"] = svc.clock()
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"APPROVED: all {len(checks)} checks passed. {vol} lots, risking ${risk_amt:,.2f}.",
                           data={"checks": ctx.checks, "volume": vol, "risk_amount": risk_amt})
