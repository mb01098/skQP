"""Public crypto exchange prices (Binance, Coinbase, Kraken). Read-only: no API key, no orders."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional

from ..config import CRYPTO
from .indicators import SPECS

log = logging.getLogger("quantpilot.exchange")

BAR = 300
DAY = 86400
DAYS_KEPT = 200  # enough for the 20-day average range to settle
BARS_KEPT = 1000  # the Cartographer needs 864 + the sweep window
LABELS = {"binance": "Binance", "coinbase": "Coinbase", "kraken": "Kraken"}
EXCHANGES = tuple(LABELS)
PAGE = {"binance": 1000, "coinbase": 300, "kraken": 720}
INTERVAL = {"binance": {BAR: "5m", DAY: "1d"}, "coinbase": {BAR: 300, DAY: 86400}, "kraken": {BAR: 5, DAY: 1440}}
MIN_GAP_S = {"binance": 0.05, "coinbase": 0.15, "kraken": 1.1}  # stays under each public rate limit
NOT_LISTED = {"coinbase": {"TRXUSD"}}
KRAKEN_BASE = {"BTC": "XBT", "DOGE": "XDG"}


class ExchangeError(Exception):
    """A message that is safe to show in the UI."""


def _http_json(url: str) -> tuple[Any, float]:
    """GET JSON. Returns (body, exchange clock), so a wrong PC clock cannot pass off a forming candle as closed."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        date = r.headers.get("Date")
        return json.loads(r.read()), parsedate_to_datetime(date).timestamp() if date else time.time()


class ExchangeFeed:
    """Closed 5M candles and spreads for the listed coins on one exchange."""

    def __init__(self, name: str, fetch: Callable[[str], tuple[Any, float]] = _http_json) -> None:
        self.name, self.label = name, LABELS[name]
        self.instruments = tuple(c for c in CRYPTO if c not in NOT_LISTED.get(name, ()))
        self._fetch = fetch
        self._gap = MIN_GAP_S[name] if fetch is _http_json else 0.0
        self._gate = threading.Lock()
        self._next_call = 0.0
        self._locks = {i: threading.Lock() for i in self.instruments}
        self._bars: dict[str, list[dict]] = {}
        self._retry_at: dict[str, float] = {}
        self._spreads: dict[str, tuple[float, float]] = {}
        self._days: dict[str, list[dict]] = {}
        self._days_retry_at: dict[str, float] = {}

    # ---------------------------------------------------------------- transport
    def symbol(self, instrument: str) -> str:
        base = instrument[:-3]
        if self.name == "binance":
            return f"{base}USDT"
        return f"{base}-USD" if self.name == "coinbase" else f"{KRAKEN_BASE.get(base, base)}USD"

    def _get(self, url: str) -> tuple[Any, float]:
        for attempt in range(3):
            with self._gate:
                at = max(time.monotonic(), self._next_call)
                self._next_call = at + self._gap
            time.sleep(max(0.0, at - time.monotonic()))
            try:
                body, now = self._fetch(url)
                if self.name == "kraken":
                    if body.get("error"):
                        raise ExchangeError(f"Kraken: {body['error'][0]}")
                    body = body["result"]
                return body, now
            except urllib.error.HTTPError as exc:
                if exc.code in (418, 429) or exc.code < 500:  # asking again at once would only make a limit worse
                    why = "is limiting requests" if exc.code in (418, 429) else f"refused the request (HTTP {exc.code})"
                    raise ExchangeError(f"{self.label} {why}.") from exc
            except (OSError, ValueError):
                pass
            time.sleep(0.5 * (attempt + 1) if self._gap else 0)
        raise ExchangeError(f"{self.label} did not answer. Check the internet connection.")

    # ---------------------------------------------------------------- candles
    def _page(self, instrument: str, start: int, end: int, bar: int = BAR) -> list[dict]:
        """Closed candles opening in [start, end). Kraken ignores ``end`` and only keeps the last 720."""
        s, iv = self.symbol(instrument), INTERVAL[self.name][bar]
        if self.name == "binance":
            body, now = self._get(f"https://data-api.binance.vision/api/v3/klines?symbol={s}&interval={iv}&limit=1000&startTime={start * 1000}&endTime={end * 1000 - 1}")
            rows = [(r[0] // 1000, r[1], r[2], r[3], r[4], r[5]) for r in body]
        elif self.name == "coinbase":
            body, now = self._get(f"https://api.exchange.coinbase.com/products/{s}/candles?granularity={iv}&start={start}&end={end - 1}")
            rows = [(r[0], r[3], r[2], r[1], r[4], r[5]) for r in body]  # time, low, high, open, close, volume
        else:
            body, now = self._get(f"https://api.kraken.com/0/public/OHLC?pair={s}&interval={iv}&since={start - 1}")
            rows = [(r[0], r[1], r[2], r[3], r[4], r[6]) for r in next(v for k, v in body.items() if k != "last")]
        return [{"time": int(t), "open": float(o), "high": float(h), "low": float(lo), "close": float(c), "volume": float(v)}
                for t, o, h, lo, c, v in sorted(rows, key=lambda r: r[0]) if start <= t < end and t + bar <= now]

    def _range(self, instrument: str, start: int, end: int, progress: Optional[Callable[[float], None]] = None, bar: int = BAR) -> list[dict]:
        step = PAGE[self.name] * bar
        starts = list(range(start, end, step))
        out: dict[int, dict] = {}
        with ThreadPoolExecutor(4) as pool:
            for n, page in enumerate(pool.map(lambda a: self._page(instrument, a, min(end, a + step), bar), starts), 1):
                out.update((c["time"], c) for c in page)
                if progress:
                    progress(n / len(starts))
        return [out[t] for t in sorted(out)]

    def rates(self, instrument: str, count: int = BARS_KEPT) -> list[dict]:
        """Closed candles, oldest first. Asks the exchange only when a new candle should have closed."""
        if instrument not in self._locks:
            return []
        with self._locks[instrument]:
            bars = self._bars.get(instrument, [])
            now = time.time()
            due = not bars or now >= bars[-1]["time"] + 2 * BAR + 1
            if due and now >= self._retry_at.get(instrument, 0.0):
                self._retry_at[instrument] = now + 4
                end = int(now) // BAR * BAR + 2 * BAR
                oldest = end - min(BARS_KEPT, PAGE["kraken"] if self.name == "kraken" else BARS_KEPT) * BAR
                start = max(oldest, bars[-1]["time"] + BAR) if bars else oldest
                bars = (bars + self._range(instrument, start, end))[-BARS_KEPT:]
                self._bars[instrument] = bars
            return bars[-count:]

    def daily(self, instrument: str) -> list[dict]:
        """Closed UTC days, oldest first (kept until the next day closes)."""
        if instrument not in self._locks:
            return []
        with self._locks[instrument]:
            days, now = self._days.get(instrument, []), time.time()
            if (not days or now >= days[-1]["time"] + 2 * DAY) and now >= self._days_retry_at.get(instrument, 0.0):
                self._days_retry_at[instrument] = now + 20
                end = int(now) // DAY * DAY + DAY
                days = self._days[instrument] = self._range(instrument, end - DAYS_KEPT * DAY, end, bar=DAY) or days
            return days

    def between(self, instrument: str, start: int, end: int) -> list[dict]:
        """5M candles in [start, end), to catch up after the app was closed. Goes back 60 days at most."""
        return self._range(instrument, max(start, end - 60 * DAY), end)

    def daily_history(self, instrument: str, days: int) -> list[dict]:
        """Past closed days for a trend test, with today's spread (in %) applied to each."""
        if instrument not in self.instruments:
            raise ExchangeError(f"{self.label} does not list {instrument}.")
        end = int(time.time()) // DAY * DAY + DAY
        bars = self._range(instrument, end - days * DAY, end, bar=DAY)
        pct = self.spread(instrument) / bars[-1]["close"] if bars else 0.0
        return [{**b, "spread": b["close"] * pct} for b in bars]

    def last_price(self, instrument: str) -> Optional[float]:
        bars = self._bars.get(instrument)
        return bars[-1]["close"] if bars else None

    def spread(self, instrument: str) -> float:
        """Current ask minus bid in price units (kept for 20 seconds)."""
        at, value = self._spreads.get(instrument, (0.0, 0.0))
        if time.time() - at < 20:
            return value
        s = self.symbol(instrument)
        if self.name == "binance":
            body, _ = self._get(f"https://data-api.binance.vision/api/v3/ticker/bookTicker?symbol={s}")
            bid, ask = float(body["bidPrice"]), float(body["askPrice"])
        elif self.name == "coinbase":
            body, _ = self._get(f"https://api.exchange.coinbase.com/products/{s}/ticker")
            bid, ask = float(body["bid"]), float(body["ask"])
        else:
            body, _ = self._get(f"https://api.kraken.com/0/public/Ticker?pair={s}")
            row = next(iter(body.values()))
            bid, ask = float(row["b"][0]), float(row["a"][0])
        if not 0 < bid <= ask:
            raise ExchangeError(f"{self.label} has no live quote for {instrument}.")
        self._spreads[instrument] = (time.time(), ask - bid)
        return ask - bid

    def spread_points(self, instrument: str) -> float:
        return self.spread(instrument) / SPECS[instrument].point

    def history(self, instrument: str, days: int, progress: Optional[Callable[[float], None]] = None) -> list[dict]:
        """Past candles for the Backtest Lab. Exchanges do not publish old spreads, so today's (in %) is applied to each."""
        if instrument not in self.instruments:
            raise ExchangeError(f"{self.label} does not list {instrument}.")
        if self.name == "kraken":
            raise ExchangeError("Kraken only publishes the last 2.5 days of 5-minute candles. Pick Binance or Coinbase prices for a backtest.")
        end = int(time.time()) // BAR * BAR + BAR
        bars = self._range(instrument, end - days * 86400, end, progress)
        pct = self.spread(instrument) / bars[-1]["close"] if bars else 0.0
        return [{**b, "spread": b["close"] * pct} for b in bars]
