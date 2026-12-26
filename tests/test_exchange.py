"""Exchange price feed (fake HTTP) and the rules that apply to real crypto prices."""
from __future__ import annotations

import asyncio
import time
import urllib.error
from types import SimpleNamespace

import pytest

from backend.config import CRYPTO, Settings
from backend.core.exchange import EXCHANGES, ExchangeError, ExchangeFeed
from backend.core.indicators import SPECS, fmt_price
from backend.core.orchestrator import Orchestrator, Services
from backend.core.paper_engine import PaperEngine
from backend.core.risk import GuardianState, RiskRules, evaluate

NOW = int(time.time()) // 300 * 300 + 10  # ten seconds into a forming candle
OPENS = [NOW // 300 * 300 - 300 * k for k in range(3, -1, -1)]  # the last one is still forming


def reply(url: str):
    """The same four candles (o 10, h 12, l 9, c 11, v 5) in each exchange's own layout."""
    if "bookTicker" in url:
        return {"bidPrice": "10.99", "askPrice": "11.01"}, NOW
    if "klines" in url:
        return [[t * 1000, "10", "12", "9", "11", "5", 0] for t in OPENS], NOW
    if "/candles" in url:
        return [[t, 9, 12, 10, 11, 5] for t in reversed(OPENS)], NOW
    return {"error": [], "result": {"XX": [[t, "10", "12", "9", "11", "10.5", "5", 3] for t in OPENS], "last": 1}}, NOW


@pytest.mark.parametrize("name", EXCHANGES)
def test_every_exchange_gives_the_same_closed_candles(name):
    bars = ExchangeFeed(name, reply).rates("BTCUSD")
    assert [b["time"] for b in bars] == OPENS[:-1]  # forming candle dropped
    assert all((b["open"], b["high"], b["low"], b["close"], b["volume"]) == (10, 12, 9, 11, 5) for b in bars)


def test_rates_are_cached_until_the_next_close():
    calls = []
    feed = ExchangeFeed("binance", lambda u: calls.append(u) or reply(u))
    feed.rates("BTCUSD")
    n = len(calls)
    feed.rates("BTCUSD")
    assert len(calls) == n


def test_symbols_and_missing_markets():
    assert ExchangeFeed("kraken").symbol("BTCUSD") == "XBTUSD" and ExchangeFeed("kraken").symbol("DOGEUSD") == "XDGUSD"
    assert ExchangeFeed("binance").symbol("ETHUSD") == "ETHUSDT" and ExchangeFeed("coinbase").symbol("ETHUSD") == "ETH-USD"
    cb = ExchangeFeed("coinbase", reply)
    assert "TRXUSD" not in cb.instruments and cb.rates("TRXUSD") == []
    with pytest.raises(ExchangeError, match="2.5 days"):
        ExchangeFeed("kraken", reply).history("BTCUSD", 30)


def test_rate_limit_is_not_retried_and_outage_is_reported():
    calls = []

    def limited(url):
        calls.append(url)
        raise urllib.error.HTTPError(url, 429, "slow down", {}, None)

    with pytest.raises(ExchangeError, match="limiting"):
        ExchangeFeed("binance", limited).rates("BTCUSD")
    assert len(calls) == 1

    def offline(_):
        raise OSError("no network")

    with pytest.raises(ExchangeError, match="did not answer"):
        ExchangeFeed("binance", offline).rates("BTCUSD")


def test_history_carries_a_spread():
    bars = ExchangeFeed("binance", reply).history("BTCUSD", 1)
    assert bars and all(abs(b["spread"] - 0.02) < 1e-9 for b in bars)


def test_every_coin_has_a_spec_and_enough_decimals():
    assert len(CRYPTO) == 10 and all(c in SPECS for c in CRYPTO)
    assert fmt_price("DOGEUSD", 0.05037) == "0.050370"


def test_fees_are_charged_on_entry_partial_and_exit():
    eng = PaperEngine(10000)
    eng.open(signal_id="a", instrument="ETHUSD", direction="LONG", volume=2, price=100, sl=99, tp1=102, tp2=103, ts=1, fee_pct=0.1)
    assert eng.balance == pytest.approx(9999.8)
    eng.on_candle("ETHUSD", {"time": 2, "open": 100, "high": 104, "low": 99.5, "close": 103})
    gross, fees = 2 + 3, 0.2 + 0.102 + 0.103
    assert eng.balance == pytest.approx(10000 + gross - fees)
    assert eng.closed[0].realized_pnl == pytest.approx(gross - fees, abs=0.02)


def test_coin_spread_limit_is_a_percentage():
    def spread_ok(points):
        checks, _, _ = evaluate(RiskRules(), GuardianState(), instrument="DOGEUSD", direction="LONG", entry=0.05, stop=0.0498, tp1=0.0504,
                                confidence=8, session="ASIAN", spread_points=points, equity=1e4, open_trades=0, signal_id="d", level_key="d",
                                candle_hour_utc=3, analyst_bias="BULLISH_SWEEP_LONG")
        return next(c.passed for c in checks if c.name == "Spread")
    assert spread_ok(40) and not spread_ok(60)  # 0.08% and 0.12% of price


@pytest.fixture
def desk(tmp_path):
    hub = SimpleNamespace(emit=lambda *a: None)
    svc = Services(Settings(db_path=str(tmp_path / "t.db")), hub, mt5_module=SimpleNamespace())
    svc.exchanges = {n: ExchangeFeed(n, reply) for n in EXCHANGES}
    return svc


def _open_btc(svc, price):
    return svc.paper.open(signal_id="a", instrument="BTCUSD", direction="LONG", volume=1, price=price, sl=price * .99, tp1=price * 1.02, tp2=price * 1.03)


def test_switching_prices_closes_trades_at_the_old_price(desk):
    old = desk.last_price("XAUUSD")
    pos = desk.paper.open(signal_id="a", instrument="XAUUSD", direction="LONG", volume=0.1, price=old, sl=old * .99, tp1=old * 1.02, tp2=old * 1.03)
    desk.switch_source("binance")
    assert pos.exit_price == old and desk.paper.balance == pytest.approx(10000) and not desk.paper.positions
    assert desk.instruments() == CRYPTO and desk.mode_label() == "PAPER"
    assert _open_btc(desk, 50.0) and desk.last_price("BTCUSD") == 50.0  # never a synthetic price


def test_exchange_cycle_trades_only_fresh_closes(desk):
    orch, runs = Orchestrator(desk), []
    orch.run_pipeline = lambda inst, pace, levels_only: runs.append((inst, levels_only))
    desk.switch_source("binance")
    asyncio.run(orch._exchange_cycle("binance"))
    stale = time.time() - OPENS[-1] > 60
    assert sorted(runs) == sorted((c, stale) for c in CRYPTO)
    asyncio.run(orch._exchange_cycle("binance"))
    assert len(runs) == 10  # nothing new closed


def test_missed_candles_still_hit_the_stop(desk):
    orch = Orchestrator(desk)
    orch.run_pipeline = lambda *a: None
    desk.switch_source("binance")
    desk.state.last_seen_bar["BTCUSD"] = OPENS[0]
    pos = _open_btc(desk, 10.0)  # stop 9.9; the first missed candle trades down to 9
    asyncio.run(orch._exchange_cycle("binance"))
    assert pos.status == "closed" and pos.close_reason == "Stop loss" and pos.closed_at == OPENS[1]
