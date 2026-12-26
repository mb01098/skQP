"""Executioner: sends Guardian-approved orders to the paper engine (default) or the MT5 bridge."""
from __future__ import annotations

from ..config import EXCHANGE_FEE_PCT
from ..core.brokers import Broker, BrokerError, BrokerRefused
from ..core.exchange import EXCHANGES
from ..core.indicators import SPECS
from ..core.models import AgentResult, AgentStatus
from .base import Agent, CycleContext


class ExecutionerAgent(Agent):
    name = "Executioner"
    role = "Execution"

    def _run(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        # Hard gate: nothing executes without Guardian approval, regardless of Analyst output.
        if not ctx.approved or ctx.setup is None or ctx.decision is None:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Not approved by Guardian: nothing sent.")
        setup, plan = ctx.setup, ctx.decision.trade_plan
        if setup.strategy == "trend" and (svc.state.execution == "mt5" or ctx.source not in EXCHANGES):
            ctx.outcome = "skipped"
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="The daily trend does not trade on MetaTrader: nothing sent.")
        if svc.state.execution == "mt5":
            if not svc.mt5.is_ready():
                ctx.outcome = "error"
                return AgentResult(agent=self.name, status=AgentStatus.ERROR,
                                   summary="MT5 not ready: order NOT sent. Check the MT5 status card for the fix.")
            res = svc.mt5.place_order(signal_id=setup.signal_id, instrument=ctx.instrument, direction=setup.direction,
                                      volume=ctx.volume, sl=plan.stop_loss, tp1=plan.take_profit_1, tp2=plan.take_profit_2,
                                      cooldown_s=60.0)
            ctx.execution = {"venue": "mt5", **res.to_dict()}
            if not res.ok:
                ctx.outcome = "vetoed" if res.duplicate else "error"
                return AgentResult(agent=self.name, status=AgentStatus.ERROR if not res.duplicate else AgentStatus.SKIP,
                                   summary=f"MT5: {res.message}", data=ctx.execution)
            ctx.outcome = "taken"
            svc.on_trade_placed(ctx, venue="mt5", ticket=res.ticket, price=res.price, volume=res.volume)
            return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                               summary=f"{res.message} · {setup.direction} {res.volume} {res.symbol} @ {res.price}",
                               data=ctx.execution)
        if ctx.source != svc.state.data_source:
            ctx.outcome = "skipped"
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Market data source changed: nothing sent.")
        broker = svc.broker()
        if broker:
            return self._broker(ctx, broker)
        price, fee_pct = plan.entry_price, 0.0
        if ctx.source != "demo":  # real prices: pay the live spread and the exchange fee
            cost = ctx.spread_points * SPECS[ctx.instrument].point
            price = round(price + (cost if setup.direction == "LONG" else -cost), SPECS[ctx.instrument].digits)
            fee_pct = EXCHANGE_FEE_PCT.get(ctx.source, 0.0)
        pos = svc.paper.open(signal_id=setup.signal_id, instrument=ctx.instrument, direction=setup.direction,
                             volume=ctx.volume, price=price, sl=plan.stop_loss, tp1=plan.take_profit_1,
                             tp2=plan.take_profit_2, ts=setup.confirm_time, fee_pct=fee_pct, strategy=setup.strategy)
        if setup.strategy == "trend":
            pos.managed_day = ctx.days[-1]["time"]
        ctx.execution = {"venue": "paper", "position": pos.model_dump()}
        ctx.outcome = "taken"
        svc.log_order("paper", "filled", "Bought" if setup.direction == "LONG" else "Sold short", ctx.instrument, "BUY" if setup.direction == "LONG" else "SELL", pos.volume, pos.entry_price)
        svc.on_trade_placed(ctx, venue="paper", ticket=None, price=pos.entry_price, volume=pos.volume)
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"Paper {setup.direction} {pos.volume} {ctx.instrument} @ {pos.entry_price} · SL {pos.stop_loss}"
                           + (" (follows the price)" if setup.strategy == "trend" else f" · TP1 {pos.take_profit_1} · TP2 {pos.take_profit_2}"),
                           data=ctx.execution)

    def _broker(self, ctx: CycleContext, broker: Broker) -> AgentResult:
        """Buy on a broker's paper account. The desk books the broker's own fill, never its own estimate."""
        svc, setup = ctx.services, ctx.setup
        if setup.strategy != "trend":  # sweeps need short selling and part closes, which spot accounts do not have
            ctx.outcome = "vetoed"
            return AgentResult(agent=self.name, status=AgentStatus.VETO, summary=f"{broker.label} trades the daily trend only: nothing sent.")
        client_id = f"qp-b-{ctx.instrument}-{ctx.days[-1]['time']}"  # one per coin and day; Binance allows 36 characters
        with svc.trade_lock:
            if svc.broker() is not broker:
                ctx.outcome = "skipped"
                return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Trading account changed: nothing sent.")
            try:
                fill = broker.buy(ctx.instrument, ctx.volume, setup.entry_price, client_id)
            except BrokerError as exc:
                refused = isinstance(exc, BrokerRefused)
                ctx.outcome = "vetoed" if refused else "error"
                if not refused:  # no answer: let the next 5M close try the same order again
                    svc.guardian_state.processed_ids.discard(setup.signal_id)
                    svc.guardian_state.recent_signals.pop(f"{ctx.instrument}:{setup.level.name}", None)
                svc.log_order(broker.id, "refused" if refused else "failed", str(exc), ctx.instrument, "BUY", ctx.volume, None)
                return AgentResult(agent=self.name, status=AgentStatus.VETO if refused else AgentStatus.ERROR, summary=str(exc))
            pos = svc.paper.open(signal_id=setup.signal_id, instrument=ctx.instrument, direction="LONG", volume=fill.qty, price=fill.price,
                                 sl=setup.stop_loss, tp1=0.0, tp2=0.0, ts=setup.confirm_time, fee_pct=broker.fee_pct, strategy="trend", venue=broker.id)
            pos.managed_day = ctx.days[-1]["time"]
            svc.save_paper()
        svc.log_order(broker.id, "filled", "Bought: daily trend", ctx.instrument, "BUY", fill.qty, fill.price, fill.order_id)
        ctx.execution, ctx.outcome = {"venue": broker.id, "position": pos.model_dump()}, "taken"
        svc.on_trade_placed(ctx, venue=broker.id, ticket=None, price=fill.price, volume=fill.qty)
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0, data=ctx.execution,
                           summary=f"{broker.label}: bought {fill.qty} {ctx.instrument} @ {fill.price} · SL {pos.stop_loss} (follows the price)")
