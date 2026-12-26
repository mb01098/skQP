"""Backtest of a plug-in strategy on one or many coins that share one account."""
from __future__ import annotations

import time
from collections import Counter
from typing import Callable, Optional

from ..core.backtest import summarize
from .base import BAR, Options, Signal, Strategy, clean
from .book import Book
from .universe import BIAS, Universe

DISCLAIMER = "Hypothetical results on past prices. They are not evidence of future profit."


def _part(trades: list, lo: float, hi: float) -> dict:
    pnl = [t.realized_pnl for t in trades if lo <= t.opened_at < hi]
    won, lost = sum(p for p in pnl if p > 0), -sum(p for p in pnl if p < 0)
    return {"from": int(lo), "to": int(hi), "trades": len(pnl), "win_rate": round(sum(p > 0 for p in pnl) / len(pnl) * 100, 1) if pnl else 0.0,
            "net_pnl": round(sum(pnl), 2), "profit_factor": round(won / lost, 2) if lost else None}


def run(strategy: Strategy, history: dict[str, list[dict]], options: Optional[Options] = None, balance: float = 10000.0, fee_pct: float = 0.0,
        start: int = 0, universe: Optional[Universe] = None, progress: Optional[Callable[[float], None]] = None) -> dict:
    """Decide on closed candles, fill at the next 5M open, then apply that candle's stop and target.

    Candles may carry a ``spread`` (price units). Entries before ``start`` are skipped: those candles only warm up the averages.
    """
    t0, o = time.time(), options or strategy.options
    book, universe = Book(strategy.id, balance), universe or Universe.load()
    bars = {c: clean(b) for c, b in history.items()}
    data = {c: strategy.prepare(b, o) for c, b in bars.items()}
    at = {c: {b["time"]: b for b in bs} for c, bs in bars.items()}
    times = [t for t in sorted({t for x in at.values() for t in x}) if t >= start]
    pending: dict[str, Signal] = {}
    decided = 0  # when the pending signals were given: they fill at that moment or not at all
    skipped, vetoes, markers, curve = Counter(), Counter(), [], []
    taken = 0

    def left(pos) -> None:  # noqa: ANN001
        markers.append({"time": int(pos.closed_at), "type": "exit", "instrument": pos.instrument, "pnl": pos.realized_pnl, "reason": pos.close_reason})

    for n, t in enumerate(times):
        book.roll_day(t)
        today = [(c, at[c][t]) for c in bars if t in at[c]]
        waiting, pending = pending, {}
        for c, bar in today:
            sig = waiting.pop(c, None) if t == decided else None
            if sig:
                pos, why = book.enter(c, sig, bar["open"], bar.get("spread", 0.0), fee_pct, float(t), o)
                if pos:
                    taken += 1
                    markers.append({"time": t, "type": "entry", "instrument": c, "direction": "LONG", "price": pos.entry_price, "level": sig.level_name})
                else:
                    vetoes[why] += 1
        vetoes["Next candle missing"] += len(waiting)
        for c, bar in today:
            for pos in book.on_bar(c, bar, bar.get("spread", 0.0), o):
                left(pos)
        close = t + BAR
        if close % strategy.step == 0:
            decided = close
            for c, _ in today:
                if book.engine.open_positions(c):
                    continue
                sig = strategy.signal(data[c], close, o) if universe.allows(c, close) else "Not in the coin list."
                if isinstance(sig, str):
                    skipped[sig] += 1
                else:
                    pending[c] = sig
        curve.append({"time": t, "equity": book.engine.equity()})
        if progress and n % 2000 == 0:
            progress(n / len(times))
    for pos in book.engine.open_positions():
        last = bars[pos.instrument][-1]
        book.close(pos, last["close"], last.get("spread", 0.0), "End of test", last["time"] + BAR, o)
        left(pos)
    if curve:
        curve[-1]["equity"] = book.engine.equity()
    vetoes = Counter({k: v for k, v in vetoes.items() if v})
    trades = book.engine.closed
    out = summarize(book.engine, curve, balance)
    for row, p in zip(out["trades"], trades):
        row.update(instrument=p.instrument, volume=p.initial_volume, stop=p.initial_stop, target=p.take_profit_1)
    out["equity_curve"] = curve[::12] + curve[-1:]  # hourly points are enough to draw
    first, end = (times[0], times[-1] + BAR) if times else (0, 0)
    split = first + (end - first) * 0.7
    return {
        "instrument": next(iter(history)) if len(history) == 1 else "ALL", "strategy": strategy.id, "strategy_label": strategy.label, "days": round((end - first) / 86400),
        "candles": sum(len(b) for b in bars.values()), "spread_charged": True, "fee_pct": fee_pct, "options": o.to_dict(), "elapsed_s": round(time.time() - t0, 2), **out,
        "decisions": {"taken": taken, "vetoed": sum(vetoes.values()), "skipped": sum(skipped.values())}, "veto_reasons": dict(vetoes),
        "skip_reasons": dict(skipped.most_common()), "markers": markers, "first_70pct": _part(trades, first, split), "last_30pct": _part(trades, split, end + 1),
        "per_coin": {c: _part([t for t in trades if t.instrument == c], first, end + 1) for c in history},
        "warnings": [] if universe.point_in_time else [BIAS], "disclaimer": DISCLAIMER,
    }
