"""Plug-in strategies: selection, separation from the daily trend, candle timing, bad data, costs, sizing, exits and limits."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.core.exchange import EXCHANGES, ExchangeFeed
from backend.core.orchestrator import Orchestrator, Services
from backend.strategies import STRATEGIES
from backend.strategies.backtest import run
from backend.strategies.base import BAR, Signal, Strategy, aggregate, clean
from backend.strategies.book import Book
from backend.strategies.universe import Universe

ID = "intraday_pullback"
PB = STRATEGIES[ID]
T0 = 1_790_000_000 // 86400 * 86400
FREE = replace(PB.options, slippage_pct=0.0, min_spread_pct=0.0)
ALL = Universe({"snapshots": [{"from": "1970-01-01", "coins": ["ETHUSD", "SOLUSD", "BNBUSD", "BTCUSD"]}]})


def bar(t, o, h=None, lo=None, c=None):
    c = o if c is None else c
    return {"time": t, "open": o, "high": max(o, c) if h is None else h, "low": min(o, c) if lo is None else lo, "close": c, "volume": 1.0}


def path(points, start=T0):
    """5M candles along straight lines through (hour, price) points."""
    out, prev = [], points[0][1]
    for (h0, p0), (h1, p1) in zip(points, points[1:]):
        n = round((h1 - h0) * 12)
        for i in range(1, n + 1):
            c = p0 + (p1 - p0) * i / n
            out.append(bar(start + len(out) * BAR, prev, max(prev, c) + 0.02, min(prev, c) - 0.02, c))
            prev = c
    return out


# steady rise, swing high near 142, dip, breakout to 147, pullback to the old high, bounce
SCENE = [(0, 100), (180, 110), (200, 142), (204, 140), (208, 147), (211, 142.1), (213, 145), (230, 156)]


def signals(bars, o=PB.options):
    d = PB.prepare(clean(bars), o)
    return {t: s for t in range(bars[0]["time"] + 900, bars[-1]["time"] + BAR + 1, 900) if isinstance(s := PB.signal(d, t, o), Signal)}


SIG = Signal(key="k", price=100.0, stop=98.0, target=106.0, level=99.0, level_name="L", reason="r")


# ------------------------------------------------------------------ rules and timing
def test_buys_a_held_pullback_in_an_uptrend():
    found = signals(path(SCENE))
    t, s = next(iter(found.items()))
    assert T0 + 211 * 3600 <= t <= T0 + 212 * 3600
    assert s.stop < s.level < s.price < s.target and s.level == pytest.approx(142, abs=0.3) and s.target == pytest.approx(147, abs=0.3)


def test_no_signal_when_support_breaks_or_the_market_is_down_or_choppy():
    assert not signals(path([*SCENE[:5], (213, 134), (230, 130)]))
    assert not signals(path([(0, 200), (240, 100)]))
    d = PB.prepare(path([(h, 100 + (h // 4 % 2) * 3) for h in range(0, 242, 4)]), PB.options)
    assert {PB.signal(d, T0 + 230 * 3600 + 900 * k, PB.options) for k in range(8)} <= {"No 1-hour uptrend.", "Choppy: the 1-hour trend is not clear."}


def test_no_look_ahead():
    bars = path(SCENE)
    full = signals(bars)
    assert full
    for t in full:
        past = [b for b in bars if b["time"] + BAR <= t]
        assert PB.signal(PB.prepare(past, PB.options), t, PB.options) == full[t]  # the future changes nothing
        wild = past + [bar(b["time"], 1.0, 999.0, 0.5) for b in bars if b["time"] >= t]
        assert PB.signal(PB.prepare(wild, PB.options), t, PB.options) == full[t]
        assert isinstance(PB.signal(PB.prepare(past[:-1], PB.options), t, PB.options), str)  # its last 5M candle has not closed
    early = run(PB, {"ETHUSD": bars[: 215 * 12]}, universe=ALL)
    late = run(PB, {"ETHUSD": bars}, universe=ALL)
    entries = lambda r: [m for m in r["markers"] if m["type"] == "entry"]  # noqa: E731
    assert entries(early) and entries(late)[: len(entries(early))] == entries(early)


def test_bigger_candles_need_every_part_and_bad_rows_are_dropped():
    bars = [bar(T0 + i * BAR, 100 + i) for i in range(12)]
    messy = [bars[5], *bars, {**bars[3], "close": math.nan}, {**bars[4], "low": 500.0}, {**bars[2], "time": T0 + 7}]
    assert clean(messy) == bars
    assert [c["time"] for c in aggregate(bars, 900)] == [T0 + 900 * k for k in range(4)] and aggregate(bars, 3600)[0]["close"] == 111
    assert [c["time"] for c in aggregate(bars[:4] + bars[5:], 900)] == [T0, T0 + 1800, T0 + 2700]
    assert aggregate(bars[:11], 3600) == []


def test_missing_candles_mean_no_decision():
    bars = path(SCENE)
    t = next(iter(signals(bars)))
    holed = [b for b in bars if b["time"] != t - 2 * 3600]
    assert "missing" in PB.signal(PB.prepare(holed, PB.options), t, PB.options)


# ------------------------------------------------------------------ account
def test_size_costs_and_cash():
    b, o = Book(ID, 10000.0), replace(PB.options, slippage_pct=0.1, min_spread_pct=0.0)
    pos, _ = b.enter("ETHUSD", SIG, 100.0, 0.2, 0.1, T0, o)
    assert pos.entry_price == 100.2  # half the spread plus 0.1% slippage
    b.on_bar("ETHUSD", bar(T0, 100, 100, 97, 98), 0.2, o)
    assert pos.close_reason == "Stop loss" and pos.exit_price == 97.8  # 98 less the same costs
    assert -50.01 <= pos.realized_pnl < -49 and pos.realized_pnl == pytest.approx(pos.initial_volume * (97.8 - 100.2 - 0.1002 - 0.0978), abs=0.02)
    tight = replace(SIG, stop=99.9, target=101.0)
    b = Book(ID, 10000.0)
    pos, _ = b.enter("ETHUSD", tight, 100.0, 0.0, 0.0, T0, FREE)
    assert pos.initial_volume * pos.entry_price <= 10000  # no borrowed money
    assert b.enter("SOLUSD", tight, 100.0, 0.0, 0.0, T0, FREE) == (None, "Position size")


def test_reward_to_risk_is_checked_after_costs():
    near = replace(SIG, target=103.1)  # 1.55 before costs
    assert Book(ID, 1e4).enter("ETHUSD", near, 100.0, 0.0, 0.0, T0, FREE)[0]
    assert Book(ID, 1e4).enter("ETHUSD", near, 100.0, 0.0, 0.1, T0, FREE) == (None, "Reward:risk after costs")
    assert Book(ID, 1e4).enter("ETHUSD", SIG, 97.0, 0.0, 0.0, T0, FREE)[0] is None  # opened below the stop


@pytest.mark.parametrize("candle, reason, price", [
    (bar(T0, 100, 107, 97, 105), "Stop loss", 98.0),  # both touched: the stop counts
    (bar(T0, 95, 96, 94, 95), "Stop loss", 95.0),  # gap: filled at the open
    (bar(T0, 100, 107, 99, 105), "Target", 106.0),
])
def test_exits(candle, reason, price):
    b = Book(ID, 10000.0)
    pos, _ = b.enter("ETHUSD", SIG, 100.0, 0.0, 0.0, T0, FREE)
    assert b.on_bar("ETHUSD", bar(T0 - BAR, 90), 0.0, FREE) == []  # a candle from before the trade
    assert b.on_bar("ETHUSD", candle, 0.0, FREE) == [pos] and (pos.close_reason, pos.exit_price) == (reason, price)


def test_time_limit():
    b, o = Book(ID, 1e4), replace(FREE, max_hold_hours=0.25)
    pos, _ = b.enter("ETHUSD", SIG, 100.0, 0.0, 0.0, T0, o)
    assert [len(b.on_bar("ETHUSD", bar(T0 + k * BAR, 101), 0.0, o)) for k in range(3)] == [0, 0, 1] and pos.close_reason == "Time limit"


def test_limits():
    s = lambda k: replace(SIG, key=k)  # noqa: E731
    o = replace(FREE, max_open=2, max_trades_day=3, max_daily_loss_pct=0.9, risk_pct=0.5)
    b = Book(ID, 1e4)
    enter = lambda c, k, t=T0: b.enter(c, s(k), 100.0, 0.0, 0.0, t, o)[1]  # noqa: E731
    assert b.enter("ETHUSD", s("a"), 100.0, 0.0, 0.0, T0, o)[0]
    assert enter("ETHUSD", "b") == "Already holding ETHUSD"  # never averages down
    assert b.enter("SOLUSD", s("a"), 100.0, 0.0, 0.0, T0, o)[0]
    assert enter("BNBUSD", "a") == "Max open trades"
    for c in ("ETHUSD", "SOLUSD"):
        b.on_bar(c, bar(T0, 100, 100, 97, 97), 0.0, o)
    assert enter("BNBUSD", "a") == "Daily loss limit"
    assert enter("ETHUSD", "a", T0 + 86400) == "Signal already traded"
    assert b.enter("BNBUSD", s("a"), 100.0, 0.0, 0.0, T0 + 86400, o)[0]  # a new UTC day
    b, o = Book(ID, 1e4), replace(o, max_trades_day=1)
    assert b.enter("ETHUSD", s("a"), 100.0, 0.0, 0.0, T0, o)[0] and enter("SOLUSD", "a") == "Max trades today"


def test_open_losses_count_towards_the_daily_limit():
    b, o = Book(ID, 1e4), replace(FREE, max_daily_loss_pct=0.2)
    b.enter("ETHUSD", SIG, 100.0, 0.0, 0.0, T0, o)
    b.on_bar("ETHUSD", bar(T0, 100, 100, 98.5, 98.5), 0.0, o)
    assert b.enter("SOLUSD", SIG, 100.0, 0.0, 0.0, T0 + 600, o)[1] == "Daily loss limit"


def test_options_are_checked():
    o, errors = PB.options.updated({"risk_pct": 5, "nonsense": 1, "pullback_bars": 2.5, "min_rr": "x"})
    assert o == PB.options and len(errors) == 4
    assert PB.options.updated({"ema_fast": 60})[1] and PB.options.updated({"min_rr": "2"})[0].min_rr == 2


# ------------------------------------------------------------------ backtest
class Every(Strategy):
    """Signals at every 15-minute close."""

    id, label, description, options = "every", "Every", "", FREE

    def prepare(self, bars, o):
        return {b["time"] + BAR: b["close"] for b in bars}

    def signal(self, data, t, o):
        return Signal(str(t), data[t], data[t] - 2, data[t] + 6, data[t], "L", "r") if t in data else "none"


def test_backtest_fills_at_the_next_open_and_labels_results():
    bars = [bar(T0 + i * BAR, 100 + (i == 3) * 0.5) for i in range(12)]
    r = run(Every(), {"ETHUSD": bars}, universe=ALL)
    entry = r["markers"][0]
    assert (entry["time"], entry["price"]) == (T0 + 900, 100.5)  # decided on the close at 00:15, filled at that open
    assert r["strategy"] == "every" and r["trades"][0]["reason"] == "End of test" and r["warnings"] and "not evidence" in r["disclaimer"]
    r = run(Every(), {"ETHUSD": bars[:3] + bars[4:]}, universe=ALL)
    assert r["veto_reasons"]["Next candle missing"] == 1 and r["markers"][0]["time"] == T0 + 1800


def test_coin_list_uses_the_membership_of_that_time():
    u = Universe({"point_in_time": True, "snapshots": [{"from": "2025-01-01", "coins": ["ETHUSD"]}, {"from": "2026-01-01", "coins": ["SOLUSD"]}]})
    t = lambda y: time.mktime((y, 6, 1, 0, 0, 0, 0, 0, 0))  # noqa: E731
    assert [u.allows("ETHUSD", t(y)) for y in (2024, 2025, 2026)] == [False, True, False] and u.allows("SOLUSD", t(2026))
    with pytest.raises(ValueError):
        Universe({"snapshots": [{"from": "2025-01-01", "coins": ["NOPEUSD"]}]})
    r = run(Every(), {"ETHUSD": [bar(T0 + i * BAR, 100) for i in range(12)]}, universe=u)
    assert r["decisions"]["taken"] == 0 and r["warnings"] == []


# ------------------------------------------------------------------ live paper desk
class Feed(ExchangeFeed):
    def __init__(self, bars):
        super().__init__("binance", lambda u: ([], 0))
        self.instruments, self.all, self.end = ("ETHUSD",), bars, bars[-1]["time"] + BAR

    def closed(self):
        return [b for b in self.all if b["time"] + BAR <= self.end]

    def rates(self, instrument, count=1000):
        return self.closed()[-count:]

    def between(self, instrument, start, end):
        return [b for b in self.closed() if start <= b["time"] < end]

    def daily(self, instrument):
        return []

    def spread(self, instrument):
        return 0.01


@pytest.fixture
def desk(tmp_path, monkeypatch):
    import backend.main as m

    bars = path(SCENE)
    feed, clock = Feed(bars), {"t": 0.0}
    for mod in ("core.orchestrator", "strategies.desk"):
        monkeypatch.setattr(f"backend.{mod}.time", SimpleNamespace(time=lambda: clock["t"], sleep=time.sleep))

    def make():
        svc = Services(Settings(db_path=str(tmp_path / "t.db")), m.hub, mt5_module=SimpleNamespace())
        svc.exchanges = {n: feed for n in EXCHANGES}
        svc.state.data_source = "binance"
        orch = Orchestrator(svc)
        monkeypatch.setattr(m, "services", svc)
        monkeypatch.setattr(m, "orchestrator", orch)
        return svc, orch

    def at(orch, t):
        feed.end, clock["t"] = t, t + 2.0
        asyncio.run(orch._exchange_cycle("binance"))

    monkeypatch.setattr(m.hub, "emit", lambda *a: None)
    return SimpleNamespace(make=make, at=at, api=TestClient(m.app), bars=bars, signal=next(iter(signals(bars))))


def test_daily_trend_stays_the_default_and_never_runs_the_plugin(desk, monkeypatch):
    svc, orch = desk.make()
    runs = []
    orch.run_pipeline = lambda inst, pace, stale: runs.append(inst)
    monkeypatch.setattr(svc.desks[ID], "step", lambda *a: pytest.fail("the plug-in was not selected"))
    desk.at(orch, desk.signal)
    assert Settings().crypto_strategy == "trend" == svc.strategy_for("ETHUSD") and runs == ["ETHUSD"]
    assert svc.strategy_for("ETHUSD", "demo") == "sweep"


def test_selected_while_running_and_kept_apart_from_the_daily_account(desk):
    svc, orch = desk.make()
    assert desk.api.put("/api/symbols/ETHUSD", json={"strategy": ID}).json()["strategies"]["ETHUSD"] == ID
    orch.run_pipeline = lambda *a: pytest.fail("the daily trend must not trade this coin")
    main = svc.paper.balance
    svc.desks[ID]._report("ETHUSD", None, "skipped", "an old reason")
    desk.at(orch, desk.signal - 900)
    assert not svc.desks[ID].positions() and "an old reason" not in svc.state.last_cycle["ETHUSD"]["trace"][-1]["summary"]
    desk.at(orch, desk.signal)
    pos, = svc.desks[ID].positions()
    assert pos.strategy == ID and not svc.paper.positions and svc.paper.balance == main and [p["id"] for p in svc.positions()] == [pos.id]
    assert svc.db.trader_log()[0]["account"] == ID and svc.db.decisions()[0]["summary"].startswith(f"[{ID}]")

    svc2, orch2 = desk.make()  # restart: the trade, the choice and the used signal are remembered
    assert [p.id for p in svc2.desks[ID].positions()] == [pos.id] and svc2.strategy_for("ETHUSD") == ID
    assert desk.api.put("/api/strategies/default", json={"strategy": "sweep"}).json()["ok"] and svc2.strategy_for("ETHUSD") == ID
    desk.api.put("/api/symbols/ETHUSD", json={"strategy": "trend"})
    orch2.run_pipeline = lambda *a: None
    desk.at(orch2, desk.bars[-1]["time"] + BAR)  # hours later: the candles in between are applied, though it is no longer selected
    trade, = svc2.db.account_trades(ID, 0)
    assert trade["reason"] == "Target" and trade["closed_at"] < desk.bars[-1]["time"] and svc2.db.account_trades("paper", 0) == []
    assert not svc2.desks[ID].positions() and svc2.paper.balance == main


@pytest.mark.parametrize("block", ["kill", "broker", "late", "off"])
def test_no_entry_when_blocked(desk, block):
    svc, orch = desk.make()
    desk.api.put("/api/symbols/ETHUSD", json={"strategy": ID, "enabled": block != "off"})
    if block == "kill":
        svc.guardian_state.kill_switch = True
    if block == "broker":
        svc.state.execution = "alpaca"  # plug-ins never trade while a broker account is selected
    desk.at(orch, desk.signal + (BAR if block == "late" else 0))
    assert not svc.desks[ID].positions()


def test_kill_switch_and_manual_close(desk):
    svc, orch = desk.make()
    desk.api.put("/api/strategies/default", json={"strategy": ID})
    desk.at(orch, desk.signal)
    pos, = svc.desks[ID].positions()
    assert desk.api.post(f"/api/paper/close/{pos.id}").json()["position"]["close_reason"] == "Manual close"
    assert not desk.api.post(f"/api/paper/close/{pos.id}").json()["ok"]
    svc.desks[ID].book.used.clear()
    svc.desks[ID].seen.clear()
    svc.state.last_seen_bar.clear()
    desk.at(orch, desk.signal)
    assert orch.engage_kill_switch(True, True)["closed"] and not svc.desks[ID].positions()


def test_api_lists_and_refuses_unknown(desk):
    svc, _ = desk.make()
    d = desk.api.get("/api/strategies").json()
    assert d["default"] == "trend" and [s["id"] for s in d["strategies"]] == ["trend", "sweep", ID] and d["strategies"][2]["mode"] == "paper only"
    assert not desk.api.put("/api/strategies/default", json={"strategy": "nope"}).json()["ok"]
    assert not desk.api.put("/api/symbols/ETHUSD", json={"strategy": "nope"}).json()["ok"] and svc.strategy_for("ETHUSD") == "trend"
    assert not desk.api.put(f"/api/strategies/{ID}/options", json={"options": {"risk_pct": 9}}).json()["ok"]
    assert desk.api.put(f"/api/strategies/{ID}/options", json={"risk_pct": 0.25}).status_code == 422  # not silently ignored
    assert desk.api.put(f"/api/strategies/{ID}/options", json={"options": {"risk_pct": 0.25}}).json()["options"]["risk_pct"] == 0.25
    assert desk.make()[0].desks[ID].options.risk_pct == 0.25


def test_unknown_strategy_in_env_falls_back_to_the_daily_trend(desk, monkeypatch):
    monkeypatch.setenv("CRYPTO_STRATEGY", "typo")
    assert desk.make()[0].default_strategy == "trend"
    monkeypatch.setenv("CRYPTO_STRATEGY", ID)
    assert desk.make()[0].default_strategy == ID


def test_plugins_contain_no_broker_code():
    from pathlib import Path

    import backend.strategies as pkg
    for f in Path(pkg.__file__).parent.glob("*.py"):
        assert "brokers" not in (text := f.read_text(encoding="utf-8")) and "mt5" not in text, f.name
