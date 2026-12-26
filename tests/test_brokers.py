"""Broker paper accounts: order safety, both brokers' message formats, and switching accounts."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from backend.core.brokers import BROKERS, AlpacaPaper, BinanceTestnet, BrokerError, BrokerRefused, floor_to
from tests.test_trend import T0, at, breakout_feed, make_desk  # noqa: F401 - 'at' is a fixture


class FakeBinance:
    """Enough of the Spot API to trade ETH at 104. ``lose`` drops the next order replies after executing them."""

    def __init__(self):
        self.orders, self.eth, self.lose, self.down, self.fill_share, self.posts = {}, 0.0, 0, False, 1.0, 0

    def __call__(self, method, url, headers, body):
        u = urlparse(url)
        assert u.netloc == "testnet.binance.vision"
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if self.down:
            raise OSError("no network")
        if u.path.endswith("exchangeInfo"):
            return 200, {"symbols": [{"symbol": "ETHUSDT", "status": "TRADING", "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.00010000"}, {"filterType": "NOTIONAL", "minNotional": "5.0"}]}]}
        assert q["signature"] and headers["X-MBX-APIKEY"] == "k"
        if u.path.endswith("account"):
            return 200, {"balances": [{"asset": "USDT", "free": "10000"}, {"asset": "ETH", "free": str(self.eth)}]}
        if method == "GET":
            o = self.orders.get(q["origClientOrderId"])
            return (200, o) if o else (400, {"code": -2013, "msg": "Order does not exist."})
        self.posts += 1
        assert len(q["newClientOrderId"]) <= 36
        qty = round(float(q["quantity"]) * self.fill_share, 4)
        self.eth += qty if q["side"] == "BUY" else -qty
        o = self.orders[q["newClientOrderId"]] = {"orderId": self.posts, "executedQty": str(qty), "cummulativeQuoteQty": str(qty * 104), "status": "FILLED"}
        if self.lose:
            self.lose -= 1
            raise OSError("timed out")
        return 200, o


def test_quantity_text_is_rounded_down_and_never_scientific():
    assert floor_to(0.00001999, 1e-05) == "0.00001" and floor_to(12.9, 1.0) == "12"


def test_lost_reply_is_looked_up_and_never_bought_twice():
    api = FakeBinance()
    b = BinanceTestnet("k", "s", api)
    api.lose = 1
    fill = b.buy("ETHUSD", 1.00009, 104, "id1")
    assert fill.qty == 1.0 and fill.price == 104 and api.posts == 1
    assert b.buy("ETHUSD", 1, 104, "id1").order_id == fill.order_id and api.posts == 1  # asked again: same order
    with pytest.raises(BrokerRefused, match="smallest"):
        b.buy("ETHUSD", 0.01, 104, "id2")
    with pytest.raises(BrokerRefused, match="does not trade"):
        b.buy("BTCUSD", 1, 104, "id3")
    api.eth = 0.4
    assert b.sell("ETHUSD", 1.0, "s1").qty == 0.4  # never more than the account owns
    assert b.sell("ETHUSD", 1.0, "s2") is None


def test_wrong_clock_and_wrong_keys():
    calls = []

    def send(method, url, headers, body):
        calls.append(url)
        if "/time" in url:
            return 200, {"serverTime": 10**13}
        return (200, {"balances": []}) if len(calls) > 2 else (400, {"code": -1021, "msg": "Timestamp"})

    b = BinanceTestnet("k", "s", send)
    b._account()
    assert abs(int(parse_qs(urlparse(calls[-1]).query)["timestamp"][0]) - 10**13) < 5000
    bad = AlpacaPaper("k", "s", lambda *a: (401, {"message": "unauthorized."})).check()
    assert not bad["connected"] and "not accepted" in bad["message"]
    assert not BinanceTestnet("", "").check()["connected"]


def test_alpaca_waits_for_the_fill():
    seen = []

    def send(method, url, headers, body):
        u = urlparse(url)
        assert u.netloc == "paper-api.alpaca.markets" and headers["APCA-API-KEY-ID"] == "k"
        seen.append((method, u.path))
        if u.path == "/v2/assets":
            return 200, [{"symbol": "ETH/USD", "tradable": True, "min_trade_increment": "0.000000001"}, {"symbol": "ETH/BTC", "tradable": True}]
        if "by_client_order_id" in u.path:
            return 404, {"message": "order not found"}
        if u.path == "/v2/positions/ETHUSD":
            return 200, {"qty": "0.9975", "qty_available": "0.9975"}
        if method == "POST":
            o = json.loads(body)
            assert o["symbol"] == "ETH/USD" and o["type"] == "market" and o["time_in_force"] == "gtc"
            return 200, {"id": "x", "status": "pending_new", "filled_qty": "0", "filled_avg_price": None}
        return 200, {"id": "x", "status": "filled", "filled_qty": "0.9975", "filled_avg_price": "104.5"}

    b = AlpacaPaper("k", "s", send)
    fill = b.sell("ETHUSD", 1.0, "s")
    assert fill.qty == 0.9975 and fill.price == 104.5 and ("POST", "/v2/orders") in seen and list(b.coins) == ["ETHUSD"]


def test_only_test_servers_can_be_reached():
    assert {b.base for b in BROKERS.values()} == {"https://testnet.binance.vision", "https://paper-api.alpaca.markets"}


@pytest.fixture
def on_testnet(tmp_path, monkeypatch, at):  # noqa: F811
    feed, api = breakout_feed(), FakeBinance()
    at(T0 + 305)
    svc, orch = make_desk(tmp_path, feed, monkeypatch)
    svc.brokers["binance_testnet"] = BinanceTestnet("k", "s", api)
    assert svc.use_account("binance_testnet") is None
    return SimpleNamespace(svc=svc, orch=orch, api=api, feed=feed, at=at)


def step(d, t, price):
    d.feed.bars = d.feed.bars[1:] + [d.feed.bar(t, price)]
    d.at(t + 305)
    asyncio.run(d.orch._exchange_cycle("binance"))


def test_desk_trades_on_the_broker_and_keeps_trying_to_sell(on_testnet):
    d = on_testnet
    asyncio.run(d.orch._exchange_cycle("binance"))
    pos, = d.svc.paper.open_positions()
    assert pos.venue == "binance_testnet" and d.api.eth == pos.volume and d.svc.mode_label() == "BINANCE TESTNET"
    assert "open trade" in d.svc.use_account("paper")  # its stop would stop working

    d.api.down = True
    step(d, T0 + 300, 50.0)  # through the stop, broker offline
    assert pos.status == "open" and pos.exit_reason == "Stop loss"
    d.api.down, d.api.fill_share = False, 0.5
    step(d, T0 + 600, 200.0)  # the price came back, but the desk still wants out; only half is sold
    assert pos.status == "open" and pos.volume == pytest.approx(pos.initial_volume / 2, abs=1e-3)
    d.api.fill_share = 1.0
    step(d, T0 + 900, 200.0)
    assert pos.status == "closed" and pos.exit_price == 104 and d.api.eth == pytest.approx(0, abs=1e-3)
    kinds = [r["kind"] for r in d.svc.db.trader_log()]
    assert kinds.count("filled") == 2 and kinds.count("failed") == 2
    assert d.svc.use_account("paper") is None and d.svc.paper.balance == 10000  # the built-in account is separate


def test_failed_buy_opens_nothing_and_is_tried_again(on_testnet):
    d = on_testnet
    d.api.down = True
    asyncio.run(d.orch._exchange_cycle("binance"))
    assert not d.svc.paper.positions
    d.api.down = False
    step(d, T0 + 300, 104.0)
    assert len(d.svc.paper.positions) == 1 and d.api.posts == 1


def test_account_needs_keys_before_it_can_be_chosen(tmp_path, monkeypatch, at):  # noqa: F811
    for name in ("ALPACA_PAPER_KEY", "ALPACA_PAPER_SECRET"):  # a developer's own .env must not decide this test
        monkeypatch.setenv(name, "")
    svc, _ = make_desk(tmp_path, breakout_feed(), monkeypatch)
    assert svc.use_account("alpaca") and svc.state.execution == "paper"
    rows = {a["id"]: a for a in svc.accounts()}
    assert rows["paper"]["selected"] and not rows["alpaca"]["configured"] and rows["alpaca"]["env"] == ["ALPACA_PAPER_KEY", "ALPACA_PAPER_SECRET"]
