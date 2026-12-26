"""Intraday pullback: in a 1-hour uptrend, buy when a pullback holds old resistance and a 15-minute candle closes back above it.

Hypothetical and untuned: the defaults are starting points, not the result of a search for the best numbers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Union

from .base import Options, Signal, Strategy, aggregate, atr, ema, opt

M15, H1 = 900, 3600


@dataclass(frozen=True)
class PullbackOptions(Options):
    # 1-hour trend
    ema_fast: int = opt(20, 2, 100, "1H fast average (candles)")
    ema_slow: int = opt(50, 5, 150, "1H slow average (candles)")
    slope_hours: int = opt(5, 1, 48, "The slow average must be higher than this many hours ago")
    min_gap_atr: float = opt(0.5, 0.0, 10.0, "Choppy when the averages are closer than this many 1H ATR")
    er_hours: int = opt(24, 4, 100, "Hours used to measure how direct the move was")
    min_efficiency: float = opt(0.25, 0.0, 1.0, "Choppy when net move / total move is below this (0-1)")
    # reference level
    swing_width: int = opt(3, 1, 12, "A 1H swing high is the highest of this many candles on each side")
    swing_lookback: int = opt(72, 10, 300, "Oldest swing high to use (hours)")
    # pullback and confirmation, in 15-minute ATR
    atr_len: int = opt(14, 2, 100, "ATR length (candles)")
    pullback_bars: int = opt(8, 1, 48, "The level must have been touched within this many 15M candles")
    touch_atr: float = opt(0.25, 0.0, 3.0, "Touched: a low no further than this above the level")
    hold_atr: float = opt(0.5, 0.0, 5.0, "Lost: a close further than this below the level")
    confirm_atr: float = opt(0.1, 0.0, 3.0, "Confirmed: a rising 15M candle closes at least this far above the level")
    # stop
    stop_atr: float = opt(0.25, 0.0, 5.0, "Volatility buffer: stop this far below the pullback low")
    max_stop_atr: float = opt(3.0, 0.5, 20.0, "Skip when the stop is further away than this")

    def problems(self) -> list[str]:
        return ["ema_fast must be smaller than ema_slow."] if self.ema_fast >= self.ema_slow else []


class IntradayPullback(Strategy):
    id = "intraday_pullback"
    label = "15-minute pullback (paper only)"
    description = "1-hour uptrend; buys when a pullback holds the last broken swing high and a 15-minute candle closes back above it. Target: the recent high."
    options = PullbackOptions()
    step = M15
    warmup_days = 30

    def prepare(self, bars: list[dict], o: PullbackOptions) -> dict:
        h, m = aggregate(bars, H1), aggregate(bars, M15)
        closes = [c["close"] for c in h]
        return {"h": h, "m": m, "hi": {c["time"]: i for i, c in enumerate(h)}, "mi": {c["time"]: i for i, c in enumerate(m)},
                "fast": ema(closes, o.ema_fast), "slow": ema(closes, o.ema_slow), "hatr": atr(h, o.atr_len), "matr": atr(m, o.atr_len)}

    def signal(self, d: dict, t: int, o: PullbackOptions) -> Union[Signal, str]:
        h, m = d["h"], d["m"]
        i, k = d["hi"].get(t // H1 * H1 - H1), d["mi"].get(t - M15)  # the newest candles closed at t
        if i is None or k is None:
            return "Candles are missing: no decision."
        need = max(o.er_hours, o.slope_hours)
        if i < max(3 * o.ema_slow, need, o.swing_lookback) or k < o.pullback_bars + o.atr_len:
            return "Not enough history yet."
        if h[i]["time"] - h[i - need]["time"] != need * H1 or m[k]["time"] - m[k - o.pullback_bars]["time"] != o.pullback_bars * M15:
            return "Recent candles are missing: no decision."

        # 1. broad trend on closed 1-hour candles
        fast, slow, a1 = d["fast"][i], d["slow"][i], d["hatr"][i]
        if not (fast > slow and h[i]["close"] > slow and slow > d["slow"][i - o.slope_hours]):
            return "No 1-hour uptrend."
        moves = sum(abs(h[j]["close"] - h[j - 1]["close"]) for j in range(i - o.er_hours + 1, i + 1))
        efficiency = (h[i]["close"] - h[i - o.er_hours]["close"]) / moves if moves else 0.0
        if fast - slow < o.min_gap_atr * a1 or efficiency < o.min_efficiency:
            return "Choppy: the 1-hour trend is not clear."

        # 2. support: the latest confirmed swing high that price has since closed above
        w, found = o.swing_width, None
        for j in range(i - w, max(w, i - o.swing_lookback) - 1, -1):
            top = h[j]["high"]
            if all(x["high"] <= top for x in h[j - w : j]) and all(x["high"] < top for x in h[j + 1 : j + w + 1]):  # the last of equal highs counts
                b = next((n for n in range(j + w + 1, i + 1) if h[n]["close"] > top), None)
                if b is not None:
                    found = (j, b)
                    break
        if found is None:
            return "No broken swing high to use as support."
        j, b = found
        level, broke = h[j]["high"], h[b]["time"] + H1
        if any(h[n]["close"] < level - o.hold_atr * h_atr for n, h_atr in ((n, d["hatr"][n]) for n in range(b + 1, i + 1))):
            return "Support was lost."

        # 3. the pullback touched support and held it, and this candle closes back above
        a, c = d["matr"][k], m[k]
        window = [x for x in m[k - o.pullback_bars + 1 : k + 1] if x["time"] >= broke]
        if not any(x["low"] <= level + o.touch_atr * a for x in window):
            return "Waiting for a pullback to support."
        if any(x["close"] < level - o.hold_atr * a for x in window):
            return "Support was lost."
        line = level + o.confirm_atr * a
        fresh = m[k - 1]["close"] < line or c["low"] <= level + o.touch_atr * a  # not a candle that left support long ago
        if not (c["close"] >= line and c["close"] > c["open"] and fresh):
            return "Waiting for a 15-minute close back above support."

        # 4. stop under the pullback, target at the high since the breakout
        stop = min(x["low"] for x in window) - o.stop_atr * a
        if c["close"] - stop > o.max_stop_atr * a:
            return "The stop would be too far away."
        n, target = k, 0.0
        while n >= 0 and m[n]["time"] >= h[b]["time"]:
            target = max(target, m[n]["high"])
            n -= 1
        if target <= c["close"]:
            return "No room to the recent high."
        return Signal(key=f"SWING-{h[j]['time']}", price=c["close"], stop=stop, target=target, level=level, level_name="SUPPORT_1H",
                      reason=f"1H uptrend (efficiency {efficiency:.2f}); pullback held {level:.6g} and 15M closed at {c['close']:.6g}")
