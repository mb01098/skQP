"""The metals desk: MetaTrader prices only, no coins, and never synthetic prices by accident."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.config import INSTRUMENTS, Settings
from backend.core.indicators import METALS, SPECS
from backend.core.orchestrator import Orchestrator, Services


@pytest.fixture
def desk(tmp_path, monkeypatch):
    import backend.main as m

    monkeypatch.setenv("CRYPTO_BROKERS", "off")
    svc = Services(Settings(db_path=str(tmp_path / "t.db")), m.hub, mt5_module=SimpleNamespace())
    monkeypatch.setattr(m, "services", svc)
    monkeypatch.setattr(m, "orchestrator", Orchestrator(svc))
    monkeypatch.setattr(m.hub, "emit", lambda *a: None)
    return TestClient(m.app), svc, m.orchestrator


def start(orch, connected):
    svc = orch.svc
    orch._cycle_loop = orch._broker_loop = orch._mt5_health_loop = orch._mt5_sync_loop = lambda: asyncio.sleep(0)
    svc.mt5.connect, svc.mt5.health, svc.mt5.connected = lambda: connected, lambda: {"connected": connected, "issues": []}, connected
    asyncio.run(orch.start())


def bars(closes, last_open):
    return [{"time": last_open - 300 * (len(closes) - 1 - i), "open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 1.0} for i, c in enumerate(closes)]


@pytest.mark.parametrize("saved, expected", [(None, "mt5"), ("binance", "mt5"), ("mt5", "mt5"), ("demo", "demo")])
def test_starts_on_metal_prices(desk, saved, expected):
    _, svc, orch = desk
    svc.db.kv_set("data_source", saved)
    start(orch, connected=False)
    assert svc.state.data_source == expected and bool(svc.state.banner) == (expected == "mt5")


def test_only_metals_are_offered(desk):
    c, svc, _ = desk
    svc.state.data_source = "mt5"
    assert INSTRUMENTS == METALS == svc.instruments() == tuple(svc.mt5.symbol_map) and svc.exchanges == {}
    svc.mt5.last_health = {"symbols": {"XAUUSD": True, "XCUUSD": False}}
    assert "XCUUSD" not in svc.instruments() and "XAUUSD" in svc.instruments()
    assert not c.post("/api/mode", json={"data_source": "binance"}).json()["ok"] and svc.state.data_source == "mt5"
    assert not c.post("/api/backtest", json={"instrument": "BTCUSD", "source": "binance"}).json()["ok"]
    assert not c.post("/api/backtest", json={"instrument": "BTCUSD", "source": "demo"}).json()["ok"]


def test_no_synthetic_prices_while_mt5_is_away(desk):
    c, svc, orch = desk
    svc.state.data_source, svc.mt5.connected = "mt5", False
    assert c.get("/api/candles?instrument=XAUUSD").json()["candles"] == [] and svc.last_price("XAUUSD") == 0.0
    asyncio.run(orch._mt5_cycle())
    assert svc.state.data_source == "mt5" and svc.state.banner
    svc.mt5.connected, svc.mt5.rates = True, lambda *a: []
    asyncio.run(orch._mt5_cycle())
    assert svc.state.banner is None


def test_old_closes_open_nothing_and_missed_candles_hit_the_stop(desk):
    _, svc, orch = desk
    svc.state.data_source, svc.mt5.connected = "mt5", True
    runs = []
    orch.run_pipeline = lambda inst, pace, levels_only: runs.append(levels_only)
    last = int(time.time()) // 300 * 300 - 86400  # weekend: the last close is a day old
    hist = bars([2600.0, 2500.0, 2600.0, 2600.0, 2600.0, 2600.0], last)
    svc.mt5.rates = lambda inst, tf, n: hist[-n:] if inst == "XAUUSD" else []
    pos = svc.paper.open(signal_id="a", instrument="XAUUSD", direction="LONG", volume=0.1, price=2600.0, sl=2550.0, tp1=2700.0, tp2=2750.0)
    svc.paper_seen["XAUUSD"] = hist[0]["time"]  # restarted: the second candle fell through the stop
    asyncio.run(orch._mt5_cycle())
    assert pos.status == "closed" and pos.close_reason == "Stop loss" and runs == [True]


def test_paper_trades_survive_a_restart(desk, tmp_path):
    _, svc, _ = desk
    svc.state.data_source = "mt5"
    svc.paper.open(signal_id="a", instrument="XAGUSD", direction="LONG", volume=0.1, price=30.0, sl=29.0, tp1=32.0, tp2=33.0)
    svc.save_paper()
    again = Services(svc.settings, svc.hub, mt5_module=SimpleNamespace())
    start(Orchestrator(again), connected=False)
    assert [p.instrument for p in again.paper.open_positions()] == ["XAGUSD"] and "XAGUSD" in again.paper_seen


def test_paper_size_and_spread_use_the_apps_lots(desk):
    """A broker's platinum lot can be 1 oz; the paper account counts 100 oz per lot."""
    from backend.agents.analyst import mock_decision
    from backend.agents.base import CycleContext
    from backend.agents.guardian import GuardianAgent
    from backend.agents.scout import ScoutAgent
    from backend.core.models import LiquidityLevel, Setup
    from backend.core.strategy import StrategyParams

    _, svc, _ = desk
    svc.state.data_source, svc.mt5.connected = "mt5", True
    svc.mt5.rates = lambda *a: bars([1000.0] * 200, int(time.time()) // 300 * 300)
    svc.mt5.symbol_snapshot = lambda i: {"spread_points": 500.0, "point": 0.001, "tick_value": 0.001, "tick_size": 0.001, "volume_min": 0.1,
                                         "volume_step": 0.1, "volume_max": 1000.0, "contract_size": 1.0}
    ctx = CycleContext(instrument="XPTUSD", cycle_id="x", services=svc)
    ScoutAgent().run(ctx)
    assert ctx.spread_points * SPECS["XPTUSD"].point == pytest.approx(0.5)
    ctx.setup = Setup(signal_id="s", instrument="XPTUSD", direction="LONG", level=LiquidityLevel(name="PDL", price=996.0, side="low", strength=2),
                      sweep_time=0, confirm_time=0, sweep_extreme=995.5, extension_depth=0.2, extension_unit="pct", displacement_ratio=2.4, volume_spike=True,
                      entry_price=1000.0, stop_loss=995.0, take_profit_1=1010.0, take_profit_2=1015.0, risk_reward_ratio=2.0, session="LONDON")
    ctx.decision = mock_decision(ctx.setup, StrategyParams())
    GuardianAgent().run(ctx)
    risk = abs(ctx.setup.entry_price - ctx.setup.stop_loss) * ctx.volume * SPECS["XPTUSD"].contract_size
    assert 0 < risk <= 10000 * 0.01 + 1e-6
