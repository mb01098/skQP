"""Daily trend following, buy only: buy a close above the 20-day high, then let a trailing stop follow the price.

The live desk and the backtest share these rules.
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import replace
from typing import Optional

from .indicators import SPECS, InstrumentSpec
from .models import LiquidityLevel, Position, Setup
from .paper_engine import PaperEngine
from .risk import GuardianState, RiskRules, evaluate
from .strategy import StrategyParams

DAY = 86400
ATR_DAYS = 20
LATEST_ENTRY_S = 12 * 3600  # buying up to 12 hours after the daily close did as well in tests; 18 hours did worse
CONFIDENCE = 10  # the rule is yes or no: there is nothing to score


def coin_spec(instrument: str) -> InstrumentSpec:
    """Exchanges sell small fractions of a coin, unlike MT5 lots."""
    s = SPECS[instrument]
    return replace(s, volume_min=min(s.volume_min, 0.0001), volume_step=min(s.volume_step, 0.0001)) if instrument == "BTCUSD" else s


def atr_series(days: list[dict]) -> list[float]:
    """Average true range after each day (exponential, 20 days)."""
    out: list[float] = []
    for i, d in enumerate(days):
        prev = days[i - 1]["close"] if i else d["close"]
        tr = max(d["high"], prev) - min(d["low"], prev)
        out.append(out[-1] + (tr - out[-1]) / ATR_DAYS if out else tr)
    return out


def channel(days: list[dict], i: int, n: int) -> tuple[float, float]:
    """Highest high and lowest low of the n days before day i."""
    past = days[i - n : i]
    return max(d["high"] for d in past), min(d["low"] for d in past)


def ready(i: int, params: StrategyParams) -> bool:
    return i >= max(params.trend_days, ATR_DAYS)


def trend_setup(instrument: str, days: list[dict], i: int, atr: float, entry: float, ts: int, session: str, params: StrategyParams) -> Optional[Setup]:
    """A buy when closed day ``i`` finished above the highest price of the days before it."""
    if not ready(i, params):
        return None
    top, _ = channel(days, i, params.trend_days)
    close, digits = days[i]["close"], SPECS[instrument].digits
    stop = round(entry - params.trend_atr_mult * atr, digits)
    if close <= top or not 0 < stop < entry:
        return None
    return Setup(
        strategy="trend", signal_id=f"{instrument}-TREND-{days[i]['time']}", instrument=instrument, direction="LONG",
        level=LiquidityLevel(name=f"HIGH_{params.trend_days}D", price=top, side="high"), sweep_time=ts, confirm_time=ts,
        sweep_extreme=days[i]["high"], extension_depth=round((close / top - 1) * 100, 3), extension_unit="pct", displacement_ratio=0.0,
        volume_spike=False, entry_price=round(entry, digits), stop_loss=stop, take_profit_1=0.0, take_profit_2=0.0,
        risk_reward_ratio=0.0, session=session,
    )


def next_stop(pos: Position, days: list[dict], i: int, atr: float, params: StrategyParams) -> Optional[float]:
    """Stop for the day after closed day ``i``; it never moves down. None means the trend is over: sell now."""
    if ready(i, params) and days[i]["close"] < channel(days, i, params.trend_days)[1]:
        return None
    return max(pos.stop_loss, round(days[i]["close"] - params.trend_atr_mult * atr, SPECS[pos.instrument].digits))


def free_cash(engine: PaperEngine, equity: float) -> float:
    """Balance not already in coins: spot buying has no borrowed money. Half a percent is kept for fees."""
    used = sum((p.entry_price * p.volume * SPECS[p.instrument].contract_size + p.unrealized_pnl) for p in engine.positions.values())
    return max(0.0, equity * 0.995 - used)


def run_trend_backtest(history: dict[str, list[dict]], rules: dict[str, RiskRules], params: dict[str, StrategyParams],
                       starting_balance: float = 10000.0, fee_pct: float = 0.0, start: int = 0) -> dict:
    """Trade closed daily candles of one coin or a whole account. Orders fill at the next day's open.

    Candles may carry a ``spread`` (price units), charged on every entry. ``start`` skips trades before that time.
    """
    t0 = time.time()
    engine = PaperEngine(starting_balance)
    gs = GuardianState(day_start_equity=starting_balance)
    atr = {c: atr_series(d) for c, d in history.items()}
    index = {c: {d["time"]: i for i, d in enumerate(ds)} for c, ds in history.items()}
    decisions = {"taken": 0, "vetoed": 0, "skipped": 0}
    vetoes: dict[str, int] = defaultdict(int)
    markers: list[dict] = []
    curve: list[dict] = []

    def left(p: Position) -> None:
        markers.append({"time": int(p.closed_at or 0), "type": "exit", "pnl": p.realized_pnl, "reason": p.close_reason})

    times = [t for t in sorted({t for ix in index.values() for t in ix}) if t >= start]
    for t in times:
        gs.day_start_equity = engine.equity()
        today = [(c, index[c][t]) for c in history if index[c].get(t, 0) > 0]
        for c, i in today:  # yesterday's close decides, today's open fills
            for pos in engine.open_positions(c):
                stop = next_stop(pos, history[c], i - 1, atr[c][i - 1], params[c])
                if stop is None:
                    engine._close(pos, history[c][i]["open"], "Trend ended", t)
                    left(pos)
                else:
                    pos.stop_loss = stop
        for c, i in today:
            d = history[c][i]
            setup = None if engine.open_positions(c) else trend_setup(c, history[c], i - 1, atr[c][i - 1], d["open"], t, "ASIAN", params[c])
            if setup is None:
                continue
            spread, spec, r = d.get("spread", 0.0), coin_spec(c), rules[c]
            checks, vol, _ = evaluate(
                r, gs, instrument=c, direction="LONG", entry=setup.entry_price, stop=setup.stop_loss, tp1=0.0, confidence=CONFIDENCE,
                session=setup.session, spread_points=spread / spec.point, equity=engine.equity(), open_trades=len(engine.positions),
                signal_id=setup.signal_id, level_key=c, candle_hour_utc=0, analyst_bias="TREND_LONG", spec=spec, now=float(t),
                fee_pct=fee_pct, trend=True, cash=free_cash(engine, engine.equity()),
            )
            failed = [ch.name for ch in checks if not ch.passed]
            if failed:
                decisions["vetoed"] += 1
                for name in failed:
                    vetoes[name] += 1
                continue
            engine.open(signal_id=setup.signal_id, instrument=c, direction="LONG", volume=vol, price=d["open"] + spread, sl=setup.stop_loss,
                        tp1=0.0, tp2=0.0, ts=t, fee_pct=fee_pct, strategy="trend")
            decisions["taken"] += 1
            markers.append({"time": t, "type": "entry", "direction": "LONG", "price": d["open"], "level": setup.level.name})
        for c, i in today:
            for ev in engine.on_candle(c, history[c][i]):
                markers.append({"time": t, "type": "exit", "pnl": ev["position"]["realized_pnl"], "reason": ev["reason"]})
        curve.append({"time": t, "equity": engine.equity()})
    for pos in engine.close_all({c: d[-1]["close"] for c, d in history.items() if d}, "End of test"):
        pos.closed_at = times[-1]
        left(pos)
    if curve:
        curve[-1]["equity"] = engine.equity()

    from .backtest import summarize

    return {
        "instrument": next(iter(history)) if len(history) == 1 else "ALL", "strategy": "trend", "days": len(times), "candles": len(times),
        "spread_charged": any("spread" in d for ds in history.values() for d in ds[:1]), "fee_pct": fee_pct, "elapsed_s": round(time.time() - t0, 2),
        **summarize(engine, curve, starting_balance), "decisions": decisions, "veto_reasons": dict(vetoes), "markers": markers,
        "disclaimer": "Backtests on historical data do not guarantee future results.",
    }


