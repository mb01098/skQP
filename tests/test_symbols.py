"""Per-symbol settings on top of the shared ones, and the trading cost veto."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.core.risk import GuardianState, RiskRules, evaluate


@pytest.fixture
def api(tmp_path, monkeypatch):
    import backend.main as m
    from backend.config import Settings
    from backend.core.orchestrator import Orchestrator, Services

    svc = Services(Settings(db_path=str(tmp_path / "t.db")), m.hub, mt5_module=object())
    monkeypatch.setattr(m, "services", svc)
    monkeypatch.setattr(m, "orchestrator", Orchestrator(svc))
    monkeypatch.setattr(m.hub, "emit", lambda *a: None)
    return TestClient(m.app), svc  # no context manager: the live loops stay off


def test_symbol_settings_apply_to_that_symbol_only(api):
    c, svc = api
    r = c.put("/api/symbols/SOLUSD", json={"rules": {"min_confidence": 8}, "params": {"btc_max_depth_pct": 0.8}}).json()
    assert r["ok"] and svc.rules_for("SOLUSD").min_confidence == 8 and svc.params_for("SOLUSD").btc_max_depth_pct == 0.8
    assert svc.rules_for("ETHUSD") == svc.rules and svc.params_for("ETHUSD") == svc.params
    assert c.put("/api/settings", json={"rules": {"risk_per_trade_pct": 0.5}}).json()["ok"]
    assert svc.rules_for("SOLUSD").risk_per_trade_pct == 0.5  # what it does not own still follows the shared value
    assert svc.db.kv_get("symbols") == svc.symbols
    c.put("/api/symbols/SOLUSD", json={})
    assert svc.symbols == {}


def test_bad_or_account_wide_symbol_settings_are_refused(api):
    c, svc = api
    for body in ({"rules": {"max_open_trades": 9}}, {"rules": {"risk_per_trade_pct": 5}}, {"params": {"tp1_rr": 1.0}},
                 {"params": {"btc_min_depth_pct": 0.9}}, {"params": {"nonsense": 1}}):
        r = c.put("/api/symbols/SOLUSD", json=body).json()
        assert not r["ok"] and r["errors"], body
    assert svc.symbols == {}


def test_shared_change_that_breaks_a_symbol_is_refused(api):
    c, svc = api
    assert c.put("/api/symbols/SOLUSD", json={"params": {"tp1_rr": 2.0}}).json()["ok"]
    r = c.put("/api/settings", json={"rules": {"min_rr": 3.0}, "params": {"tp1_rr": 3.0}}).json()
    assert not r["ok"] and r["errors"][0].startswith("SOLUSD") and svc.rules.min_rr == 2.0


def _checks(**over):
    kw = dict(instrument="ETHUSD", direction="LONG", entry=1000.0, stop=997.0, tp1=1006.0, confidence=8, session="LONDON", spread_points=10,
              equity=1e4, open_trades=0, signal_id="s", level_key="k", candle_hour_utc=9, analyst_bias="BULLISH_SWEEP_LONG", fee_pct=0.1)
    kw.update(over)
    checks, _, _ = evaluate(kw.pop("rules", RiskRules(max_cost_r=0.25)), GuardianState(), **kw)
    return {c.name: c for c in checks}


def test_cost_veto():
    c = _checks()["Trading costs"]  # $0.10 spread + 2 x $1 fee on a $3 stop
    assert not c.passed and c.detail.startswith("70%")
    assert _checks(stop=985.0, tp1=1030.0)["Trading costs"].passed  # same cost, $15 stop: 14%
    assert "Trading costs" not in _checks(rules=RiskRules(max_cost_r=0))


def test_switched_off_symbol_is_vetoed():
    assert not _checks(enabled=False)["Symbol on"].passed and "Symbol on" not in _checks()


@pytest.mark.parametrize("saved, expected", [(None, "binance"), ("mt5", "binance"), ("kraken", "kraken"), ("demo", "demo")])
def test_starts_on_real_prices_unless_synthetic_was_chosen(api, saved, expected):
    import asyncio

    import backend.main as m

    _, svc = api
    svc.db.kv_set("data_source", saved)

    async def go():
        m.orchestrator._cycle_loop = m.orchestrator._broker_loop = m.orchestrator._mt5_health_loop = m.orchestrator._mt5_sync_loop = lambda: asyncio.sleep(0)
        svc.mt5.mt5, svc.mt5.connect, svc.mt5.health = None, lambda: False, lambda: {"connected": False, "issues": []}
        await m.orchestrator.start()

    asyncio.run(go())
    assert svc.state.data_source == expected


def test_closed_mt5_trades_are_saved_once(api):
    from backend.core.orchestrator import Orchestrator
    c, svc = api
    orch = Orchestrator(svc)
    snap = {"deals": [
        {"ticket": 2, "position_id": 9, "symbol": "XAUUSD", "type": "BUY", "entry": "OUT", "volume": 0.1, "price": 2640.0, "profit": 12.5, "time": 200.0, "comment": "tp", "quantpilot": True},
        {"ticket": 1, "position_id": 9, "symbol": "XAUUSD", "type": "SELL", "entry": "IN", "volume": 0.1, "price": 2650.0, "profit": 0.0, "time": 100.0, "comment": "", "quantpilot": True},
        {"ticket": 3, "position_id": 8, "symbol": "XAGUSD", "type": "BUY", "entry": "OUT", "volume": 1, "price": 30.0, "profit": 5.0, "time": 150.0, "comment": "", "quantpilot": False}]}
    orch._save_mt5_trades(snap)
    orch._save_mt5_trades(snap)
    rows = svc.db.account_trades("mt5", 0)
    assert len(rows) == 1 and rows[0]["direction"] == "SHORT" and rows[0]["entry"] == 2650.0 and rows[0]["pnl"] == 12.5
