"""What a plug-in strategy provides, and candle helpers that never look ahead."""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any, Union

BAR = 300


def opt(default: float, lo: float, hi: float, text: str) -> Any:
    """A setting with its allowed range and explanation."""
    return field(default=default, metadata={"min": lo, "max": hi, "text": text})


@dataclass(frozen=True)
class Options:
    """Account limits and cost assumptions every plug-in has. Subclass it to add a strategy's own settings."""

    risk_pct: float = opt(0.5, 0.05, 2.0, "Most of the account one trade may lose at its stop, costs included (%)")
    max_daily_loss_pct: float = opt(2.0, 0.1, 10.0, "No new trades for the rest of the UTC day after this loss, open trades included (%)")
    max_trades_day: int = opt(5, 1, 100, "New trades per UTC day")
    max_open: int = opt(3, 1, 10, "Open trades at once (always one per coin)")
    min_rr: float = opt(1.5, 0.5, 10.0, "Smallest reward:risk after fees, spread and slippage")
    max_hold_hours: float = opt(24.0, 0.25, 720.0, "Close a trade after this many hours")
    slippage_pct: float = opt(0.05, 0.0, 2.0, "Assumed slippage per order (%)")
    min_spread_pct: float = opt(0.02, 0.0, 2.0, "Assume at least this spread, even when today's is smaller (%)")

    def updated(self, values: dict) -> tuple["Options", list[str]]:
        """These options with ``values`` applied, or the reasons why not."""
        spec, new, errors = {f.name: f for f in fields(self)}, {}, []
        for k, v in values.items():
            f = spec.get(k)
            if f is None:
                errors.append(f"Unknown setting {k}.")
                continue
            whole = isinstance(f.default, int)
            try:
                n = float(v)
                if isinstance(v, bool) or not math.isfinite(n) or (whole and n != int(n)):
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(f"{k} must be a {'whole ' if whole else ''}number.")
                continue
            if not f.metadata["min"] <= n <= f.metadata["max"]:
                errors.append(f"{k} must be between {f.metadata['min']:g} and {f.metadata['max']:g}.")
            new[k] = int(n) if whole else n
        if errors:
            return self, errors
        out = replace(self, **new)
        errors = out.problems()
        return (self, errors) if errors else (out, [])

    def problems(self) -> list[str]:
        """Settings that do not work together."""
        return []

    def to_dict(self) -> dict:
        return asdict(self)

    def describe(self) -> list[dict]:
        return [{"key": f.name, "value": getattr(self, f.name), "default": f.default, **f.metadata} for f in fields(self)]


@dataclass(frozen=True)
class Signal:
    """A buy decided on a closed candle. Plug-ins only buy: no shorts, no borrowed money."""

    key: str  # the same idea keeps the same key, so it is traded once
    price: float  # the close that gave the signal
    stop: float
    target: float
    level: float  # the reference price, shown on the chart
    level_name: str
    reason: str


class Strategy(ABC):
    """Rules only. Sizing, costs, limits, exits and logging belong to the desk, so live paper and backtest agree."""

    id: str
    label: str
    description: str
    options: Options = Options()
    step: int = 900  # look for a signal when a candle of this many seconds closes
    warmup_days: int = 30  # history read before the first signal (at most 60)

    @abstractmethod
    def prepare(self, bars: list[dict], o: Any) -> Any:
        """Turn clean closed 5M candles into whatever ``signal`` needs. Values for a candle may only use earlier ones."""

    @abstractmethod
    def signal(self, data: Any, t: int, o: Any) -> Union[Signal, str]:
        """A buy at time ``t`` from candles closed by then, or the reason there is none."""


# -------------------------------------------------------------------- candles
def clean(bars: list[dict]) -> list[dict]:
    """Sorted, one candle per time (the last one wins), without impossible ones."""
    out: dict[int, dict] = {}
    for b in bars:
        v = [b[k] for k in ("open", "high", "low", "close")]
        if b["time"] % BAR == 0 and all(math.isfinite(x) and x > 0 for x in v) and b["high"] >= max(v) and b["low"] <= min(v):
            out[b["time"]] = b
    return [out[t] for t in sorted(out)]


def aggregate(bars: list[dict], size: int) -> list[dict]:
    """Bigger candles from clean 5M ones. A candle with any 5M part missing (or not closed yet) is left out."""
    groups: dict[int, list[dict]] = {}
    for b in bars:
        groups.setdefault(b["time"] // size * size, []).append(b)
    return [{"time": t, "open": g[0]["open"], "high": max(b["high"] for b in g), "low": min(b["low"] for b in g), "close": g[-1]["close"],
             "volume": sum(b.get("volume", 0.0) for b in g)} for t, g in groups.items() if len(g) == size // BAR]


def ema(values: list[float], n: int) -> list[float]:
    out: list[float] = []
    for v in values:
        out.append(out[-1] + (v - out[-1]) * 2 / (n + 1) if out else v)
    return out


def atr(candles: list[dict], n: int) -> list[float]:
    """Average true range after each candle (Wilder)."""
    out: list[float] = []
    for i, c in enumerate(candles):
        prev = candles[i - 1]["close"] if i else c["open"]
        tr = max(c["high"], prev) - min(c["low"], prev)
        out.append(out[-1] + (tr - out[-1]) / n if out else tr)
    return out
