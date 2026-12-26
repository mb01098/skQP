"""Deterministic market-structure helpers: instrument specs, sessions, swings, resampling."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class InstrumentSpec:
    """Static contract details used for sizing and strategy thresholds."""

    symbol: str
    pip_size: float  # price units per pip
    point: float  # price units per broker point
    contract_size: float  # units per 1.0 lot
    volume_min: float
    volume_step: float
    volume_max: float
    digits: int
    sessions_matter: bool


METALS: tuple[str, ...] = ("XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD", "XCUUSD")
METAL_NAMES: dict[str, str] = {"XAUUSD": "gold", "XAGUSD": "silver", "XPTUSD": "platinum", "XPDUSD": "palladium", "XCUUSD": "copper"}


SPECS: dict[str, InstrumentSpec] = {
    # Gold: 1 pip = $0.10, 1 point = $0.01, 1 lot = 100 oz
    "XAUUSD": InstrumentSpec("XAUUSD", 0.10, 0.01, 100.0, 0.01, 0.01, 50.0, 2, True),
    # Other metals (broker contract sizes differ; the broker's own tick value is used for sizing when connected)
    "XAGUSD": InstrumentSpec("XAGUSD", 0.01, 0.001, 5000.0, 0.01, 0.01, 50.0, 3, True),  # silver: 1 lot = 5,000 oz
    "XPTUSD": InstrumentSpec("XPTUSD", 0.10, 0.01, 100.0, 0.01, 0.01, 50.0, 2, True),  # platinum: 1 lot = 100 oz
    "XPDUSD": InstrumentSpec("XPDUSD", 0.10, 0.01, 100.0, 0.01, 0.01, 50.0, 2, True),  # palladium: 1 lot = 100 oz
    "XCUUSD": InstrumentSpec("XCUUSD", 0.001, 0.0001, 25000.0, 0.01, 0.01, 50.0, 4, True),  # copper: 1 lot = 25,000 lb
    # Bitcoin CFD: 1 lot = 1 BTC
    "BTCUSD": InstrumentSpec("BTCUSD", 1.0, 0.01, 1.0, 0.01, 0.01, 20.0, 2, False),
    # Other coins: 1 lot = 1 coin
    "ETHUSD": InstrumentSpec("ETHUSD", 1.0, 0.01, 1.0, 0.01, 0.01, 1e4, 2, False),
    "BNBUSD": InstrumentSpec("BNBUSD", 1.0, 0.01, 1.0, 0.01, 0.01, 1e4, 2, False),
    "XRPUSD": InstrumentSpec("XRPUSD", 0.001, 0.00001, 1.0, 1.0, 1.0, 1e7, 5, False),
    "SOLUSD": InstrumentSpec("SOLUSD", 0.1, 0.001, 1.0, 0.01, 0.01, 1e5, 3, False),
    "TRXUSD": InstrumentSpec("TRXUSD", 0.001, 0.000001, 1.0, 1.0, 1.0, 1e8, 6, False),
    "HYPEUSD": InstrumentSpec("HYPEUSD", 0.1, 0.001, 1.0, 0.01, 0.01, 1e5, 3, False),
    "ZECUSD": InstrumentSpec("ZECUSD", 1.0, 0.01, 1.0, 0.01, 0.01, 1e4, 2, False),
    "DOGEUSD": InstrumentSpec("DOGEUSD", 0.0001, 0.000001, 1.0, 1.0, 1.0, 1e8, 6, False),
    "LINKUSD": InstrumentSpec("LINKUSD", 0.01, 0.0001, 1.0, 0.1, 0.1, 1e6, 4, False),
}


def fmt_price(instrument: str, value: float) -> str:
    """Price text with enough decimals for the coin (DOGE needs six, gold two)."""
    return f"{value:.{SPECS[instrument].digits}f}"


# Session windows in UTC hours [start, end)
SESSIONS_UTC: dict[str, tuple[int, int]] = {
    "ASIAN": (0, 7),
    "LONDON": (7, 12),
    "NEW_YORK": (12, 21),
}
# Where the big markets are open (UTC, winter hours), shown on the badge. The strategy keeps using SESSIONS_UTC above.
MARKETS_UTC: dict[str, tuple[int, int]] = {"Sydney": (21, 6), "Tokyo": (0, 9), "London": (7, 16), "New York": (12, 21)}
IST_OFFSET_MIN = 330


def open_markets(hour: int) -> list[str]:
    return [n for n, (a, b) in MARKETS_UTC.items() if (a <= hour < b if a < b else hour >= a or hour < b)]


def session_for(ts: int | float | datetime) -> str:
    """Return the trading session name for a UTC unix timestamp or datetime."""
    dt = ts if isinstance(ts, datetime) else datetime.fromtimestamp(float(ts), tz=timezone.utc)
    h = dt.hour
    for name, (start, end) in SESSIONS_UTC.items():
        if start <= h < end:
            return name
    return "OFF_HOURS"


def session_info(now: datetime | None = None) -> dict:
    """Session badge data: current session, UTC/IST clocks and day progress 0..1 for the arc."""
    now = now or datetime.now(timezone.utc)
    ist_minutes = (now.hour * 60 + now.minute + IST_OFFSET_MIN) % (24 * 60)
    return {
        "session": session_for(now),
        "utc": now.strftime("%H:%M"),
        "ist": f"{ist_minutes // 60:02d}:{ist_minutes % 60:02d}",
        "day_progress": (now.hour * 60 + now.minute) / 1440.0,
        "windows_utc": SESSIONS_UTC,
        "open_markets": open_markets(now.hour),
    }


def resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample an OHLCV frame (index = UTC DatetimeIndex) to a higher timeframe."""
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    out = df.resample(rule, label="left", closed="left").agg(agg).dropna()
    return out


def swing_points(df: pd.DataFrame, left: int = 2, right: int = 2) -> tuple[list[tuple[pd.Timestamp, float]], list[tuple[pd.Timestamp, float]]]:
    """Fractal swing highs/lows: a bar whose high (low) is the extreme of left+right neighbours."""
    highs: list[tuple[pd.Timestamp, float]] = []
    lows: list[tuple[pd.Timestamp, float]] = []
    h = df["high"].to_numpy()
    lo = df["low"].to_numpy()
    idx = df.index
    for i in range(left, len(df) - right):
        window_h = h[i - left : i + right + 1]
        window_l = lo[i - left : i + right + 1]
        if h[i] == window_h.max() and np.sum(window_h == h[i]) == 1:
            highs.append((idx[i], float(h[i])))
        if lo[i] == window_l.min() and np.sum(window_l == lo[i]) == 1:
            lows.append((idx[i], float(lo[i])))
    return highs, lows


def average_body(df: pd.DataFrame, lookback: int = 20) -> float:
    """Mean absolute candle body over the lookback window (excluding the latest candle)."""
    bodies = (df["close"] - df["open"]).abs()
    window = bodies.iloc[-lookback - 1 : -1] if len(bodies) > lookback else bodies.iloc[:-1]
    val = float(window.mean()) if len(window) else float(bodies.mean())
    return val if val > 0 else 1e-9


def to_frame(candles: list[dict]) -> pd.DataFrame:
    """Convert a list of {time, open, high, low, close, volume} dicts to a UTC-indexed frame."""
    df = pd.DataFrame(candles)
    df.index = pd.to_datetime(df["time"], unit="s", utc=True)
    return df[["time", "open", "high", "low", "close", "volume"]]
