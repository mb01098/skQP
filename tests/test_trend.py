"""Daily trend: signal, trailing stop, sizing, the live desk and recovery after a restart."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from backend.config import Settings
from backend.core.exchange import EXCHANGES, ExchangeFeed
from backend.core.orchestrator import Orchestrator, Services
from backend.core.risk import RiskRules
from backend.core.strategy import StrategyParams
from backend.core.trend import DAY, atr_series, channel, next_stop, run_trend_backtest, trend_setup

P = StrategyParams()
T0 = int(time.time()) // DAY * DAY


def make_days(closes, end=T0):
    """One candle per close, opening at the previous close, with a range of 2; the last one has just closed."""
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append({"time": end - (len(closes) - i) * DAY, "open": prev, "high": max(prev, c) + 0.5, "low": min(prev, c) - 0.5, "close": c, "volume": 1.0})
        prev = c
    return out


FLAT = [100 + i % 2 for i in range(30)]


def test_buys_only_a_close_above_the_highest_high_before_it():
    for last, expected in ((104, True), (101.4, False)):  # the 20-day high is 101.5
        d = make_days(FLAT + [last])
        s = trend_setup("ETHUSD", d, 30, 2.0, last, 1, "ASIAN", P)
        assert bool(s) is expected
    assert s is None and trend_setup("ETHUSD", make_days(FLAT[:10] + [200]), 10, 2.0, 200, 1, "ASIAN", P) is None  # too little history
    s = trend_setup("ETHUSD", make_days(FLAT + [104]), 30, 2.0, 104, 1, "ASIAN", P)
    assert s.stop_loss == 98 and s.level.price == channel(d, 30, 20)[0] == 101.5


def test_stop_only_moves_up_and_a_new_low_ends_the_trend():
    pos = SimpleNamespace(stop_loss=95.0, instrument="ETHUSD")
    d = make_days(FLAT + [110])
    assert next_stop(pos, d, 30, 2.0, P) == 104
    assert next_stop(pos, make_days(FLAT + [100]), 30, 9.0, P) == 95.0
    assert next_stop(pos, make_days(FLAT + [98]), 30, 2.0, P) is None


def test_backtest_uses_only_the_past_and_fills_gaps_at_the_open():
    closes = FLAT + [104, 108, 112, 116, 120]
    d = make_days(closes + [90, 91])
    d[-2].update(open=95.0, high=96.0)  # opens far below the stop
    r = run_trend_backtest({"ETHUSD": d}, {"ETHUSD": RiskRules()}, {"ETHUSD": P})
    t = r["trades"][0]
    assert r["stats"]["trades"] == 1 and t["time"] == d[31]["time"] and t["entry"] == d[31]["open"] == 104  # the day after the breakout
    assert t["exit"] == 95.0 and t["reason"] == "Trailing stop"
    cut = run_trend_backtest({"ETHUSD": d[:34]}, {"ETHUSD": RiskRules()}, {"ETHUSD": P})
    assert cut["trades"][0]["entry"] == t["entry"] and cut["equity_curve"][:-1] == r["equity_curve"][:33]  # later days change nothing earlier


def test_account_never_buys_more_than_it_has_and_respects_the_limit():
    calm = [100 + 0.01 * (i % 2) for i in range(30)] + [100.6]
    d = [{**b, "high": max(b["open"], b["close"]) + 0.01, "low": min(b["open"], b["close"]) - 0.01} for b in make_days(calm + [100.6])]
    coins = ("ETHUSD", "BNBUSD", "SOLUSD", "ZECUSD")
    r = run_trend_backtest({c: d for c in coins}, {c: RiskRules(trend_max_open=3) for c in coins}, {c: P for c in coins})
    assert r["decisions"] == {"taken": 1, "vetoed": 3, "skipped": 0} and set(r["veto_reasons"]) == {"Position size"}  # the first used all the cash
    wide = make_days(FLAT + [104, 105])
    r = run_trend_backtest({c: wide for c in coins}, {c: RiskRules(trend_max_open=3) for c in coins}, {c: P for c in coins})
    assert r["decisions"]["taken"] == 3 and r["veto_reasons"] == {"Max open trades": 1}


# ------------------------------------------------------------------ live desk
class Feed(ExchangeFeed):
    """An exchange with prices the test sets."""

    def __init__(self, days):
        super().__init__("binance", lambda u: ([], 0))
        self.instruments = ("ETHUSD",)
        self.days, self.now, self.missed = days, T0 + 600, []

    def bar(self, t, close, low=None):
        return {"time": t, "open": close, "high": close, "low": close if low is None else low, "close": close, "volume": 1.0}

    def rates(self, instrument, count=1000):
        return self.bars

    def daily(self, instrument):
        return self.days

    def between(self, instrument, start, end):
        self.asked = (start, end)
        return [b for b in self.missed if start <= b["time"] < end]

    def spread(self, instrument):
        return 0.01


def make_desk(tmp_path, feed, monkeypatch):
    svc = Services(Settings(db_path=str(tmp_path / "t.db")), SimpleNamespace(emit=lambda *a: None), mt5_module=SimpleNamespace())
    svc.exchanges = {n: feed for n in EXCHANGES}
    svc.switch_source("binance")
    svc.guardian_state.day_start_equity = svc.equity()
    return svc, Orchestrator(svc)


@pytest.fixture
def at(monkeypatch):
    """Set the clock."""
    now = {"t": T0 + 900.0}
    monkeypatch.setattr("backend.core.orchestrator.time.time", lambda: now["t"])
    return lambda t: now.update(t=float(t))


def breakout_feed():
    feed = Feed(make_days(FLAT + [104]))
    feed.bars = [feed.bar(T0 - 300 * k, 104.0) for k in range(150, -1, -1)]
    return feed


def test_live_desk_buys_once_and_survives_a_restart(tmp_path, monkeypatch, at):
    feed = breakout_feed()
    at(T0 + 305)
    svc, orch = make_desk(tmp_path, feed, monkeypatch)
    asyncio.run(orch._exchange_cycle("binance"))
    pos, = svc.paper.open_positions()
    atr = atr_series(feed.days)[-1]
    assert pos.strategy == "trend" and pos.stop_loss == round(104 - 3 * atr, 2) and pos.take_profit_1 == 0
    assert abs(pos.volume * (104 - pos.stop_loss) - 100) < 1  # 1% of 10,000

    # restart two days later: day one closed at 120 (the stop follows), then the price fell through the new stop
    svc2, orch2 = make_desk(tmp_path, feed, monkeypatch)
    svc2.load_paper()
    assert [p.id for p in svc2.paper.open_positions()] == [pos.id] and svc2.paper.balance == svc.paper.balance
    feed.days = make_days(FLAT + [104, 120], end=T0 + DAY)
    new_stop = round(120 - 3 * atr_series(feed.days)[-1], 2)
    feed.missed = [feed.bar(T0 + 300 * k, 104 + 16 * k / 288) for k in range(1, 288)] + [feed.bar(T0 + DAY, 105.0, low=104.0)]
    feed.bars = [feed.bar(T0 + 2 * DAY + 300 * k, 130.0) for k in range(150)]
    at(feed.bars[-1]["time"] + 305)
    asyncio.run(orch2._exchange_cycle("binance"))
    trade = svc2.db.trades()[0]
    assert feed.asked[0] == T0 + 300 and trade["reason"] == "Trailing stop" and trade["exit"] == min(105.0, new_stop) and trade["pnl"] > 0
    assert not svc2.paper.open_positions() and svc2.db.kv_get("account:paper")["positions"] == []


def test_a_signal_is_used_once_and_not_after_twelve_hours(tmp_path, monkeypatch, at):
    feed = breakout_feed()
    at(T0 + 305)
    svc, orch = make_desk(tmp_path, feed, monkeypatch)
    asyncio.run(orch._exchange_cycle("binance"))
    svc.close_paper("Manual close")
    assert svc.kpis()["trades"] == 1
    svc.guardian_state.processed_ids.clear()
    svc.guardian_state.recent_signals.clear()
    assert orch.run_pipeline("ETHUSD").setup is None  # not bought again the same day
    svc.db._exec("DELETE FROM decisions")
    assert orch.run_pipeline("ETHUSD").outcome == "taken"
    svc.close_paper("Manual close")
    svc.db._exec("DELETE FROM decisions")
    feed.bars = [feed.bar(T0 + 13 * 3600 - 300 * k, 104.0) for k in range(150, -1, -1)]
    assert "too late" in orch.run_pipeline("ETHUSD").trace[-1].summary


def test_coins_trade_the_trend_and_other_markets_do_not(tmp_path, monkeypatch, at):
    svc, _ = make_desk(tmp_path, breakout_feed(), monkeypatch)
    assert svc.strategy_for("ETHUSD") == "trend" and svc.strategy_for("BTCUSD", "mt5") == svc.strategy_for("BTCUSD", "demo") == "sweep"
    svc.symbols["ETHUSD"] = {"enabled": True, "strategy": "sweep", "rules": {}, "params": {}}
    assert svc.strategy_for("ETHUSD") == "sweep"
