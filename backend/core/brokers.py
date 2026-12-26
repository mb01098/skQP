"""Paper accounts at outside brokers: Binance Spot Testnet and Alpaca Paper.

Only the brokers' test servers are reachable from here, so real money can never be traded. Spot, buy first then sell.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from ..config import CRYPTO

log = logging.getLogger("quantpilot.brokers")


class BrokerError(Exception):
    """The broker could not be reached or the outcome is unknown: safe to try again. The message may be shown in the UI."""


class BrokerRefused(BrokerError):
    """The broker answered no: trying the same order again would not help."""


@dataclass
class Fill:
    qty: float
    price: float
    order_id: str


def _http(method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0", **headers})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def floor_to(qty: float, step: float) -> str:
    """Quantity rounded down to the broker's step, as plain text (never 1e-05)."""
    s = Decimal(str(step))
    text = format((Decimal(str(qty)) / s).to_integral_value(ROUND_DOWN) * s, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class Broker:
    """Shared order flow. An order id the desk chose is looked up before sending, so a retry can never trade twice."""

    id = label = base = quote = signup = ""
    fee_pct = 0.0
    env: tuple[str, str] = ("", "")
    note = ""

    def __init__(self, key: str, secret: str, send: Callable[[str, str, dict, Optional[bytes]], tuple[int, Any]] = _http) -> None:
        self._key, self._secret, self._send = key.strip(), secret.strip(), send
        self.coins: dict[str, tuple[float, float]] = {}  # instrument -> (quantity step, smallest order in quote money)
        self.last: dict = {"connected": False, "message": "" if self.configured else "Not set up yet.", "account": None, "checked_at": None}

    @property
    def configured(self) -> bool:
        return bool(self._key and self._secret)

    def _call(self, method: str, path: str, params: Optional[dict] = None) -> tuple[int, Any]:
        raise NotImplementedError

    def _request(self, method: str, path: str, params: Optional[dict] = None) -> tuple[int, Any]:
        if not self.configured:
            raise BrokerError(f"{self.label}: add your keys to .env first.")
        try:
            status, body = self._call(method, path, params)
        except (OSError, ValueError) as exc:
            raise BrokerError(f"{self.label} did not answer.") from exc
        if status == 429 or status == 418 or status >= 500:
            raise BrokerError(f"{self.label} is busy (HTTP {status}).")
        return status, body

    def _ok(self, method: str, path: str, params: Optional[dict] = None) -> Any:
        status, body = self._request(method, path, params)
        if status >= 400:
            raise BrokerRefused(f"{self.label}: {self._reason(status, body)}")
        return body

    @staticmethod
    def _reason(status: int, body: Any) -> str:
        text = str((body or {}).get("msg") or (body or {}).get("message") or f"HTTP {status}") if isinstance(body, dict) else f"HTTP {status}"
        return "the keys were not accepted. Check them in .env." if status == 401 else text[:200]

    # broker specific -------------------------------------------------
    def _load_coins(self) -> None:
        raise NotImplementedError

    def _account(self) -> dict:
        raise NotImplementedError

    def _find(self, instrument: str, client_id: str) -> Optional[Fill]:
        """The order with this id: None if the broker never got it, a Fill with qty 0 if it ended without trading."""
        raise NotImplementedError

    def _submit(self, instrument: str, side: str, qty: str, client_id: str) -> Fill:
        raise NotImplementedError

    def owned(self, instrument: str) -> float:
        raise NotImplementedError

    # shared ----------------------------------------------------------
    def check(self) -> dict:
        """Connect and read the account. Never raises: the result says what is wrong."""
        if self.configured:
            try:
                account = self._account()
                if not self.coins:
                    self._load_coins()
                self.last = {"connected": True, "message": "Connected.", "account": account, "checked_at": time.time()}
            except BrokerError as exc:
                self.last = {**self.last, "connected": False, "message": str(exc), "checked_at": time.time()}
        return self.last

    def size(self, instrument: str, qty: float, price: float) -> str:
        if not self.coins:
            self._load_coins()
        if instrument not in self.coins:
            raise BrokerRefused(f"{self.label} does not trade {instrument}.")
        step, smallest = self.coins[instrument]
        text = floor_to(qty, step)
        if float(text) <= 0 or float(text) * price < smallest:
            raise BrokerRefused(f"{self.label}: the order is below the smallest size (${smallest:g}).")
        return text

    def _place(self, instrument: str, side: str, qty: str, client_id: str) -> Fill:
        prior = self._find(instrument, client_id)
        if prior and prior.qty > 0:
            return prior
        if prior:  # that one ended without trading: a new order needs a new id
            client_id = f"{client_id}-{int(time.time())}"
        try:
            fill = self._submit(instrument, side, qty, client_id)
        except BrokerRefused:
            raise
        except BrokerError as exc:  # sent, but no answer: ask what happened
            time.sleep(1 if self._send is _http else 0)
            found = self._find(instrument, client_id)
            if not found:
                raise BrokerError(f"{self.label} did not confirm the order. The desk will check again.") from exc
            fill = found
        if fill.qty <= 0:
            raise BrokerError(f"{self.label}: the order ended without a trade.")
        return fill

    def buy(self, instrument: str, qty: float, price: float, client_id: str) -> Fill:
        return self._place(instrument, "BUY", self.size(instrument, qty, price), client_id)

    def sell(self, instrument: str, qty: float, client_id: str) -> Optional[Fill]:
        """Sell up to ``qty`` of what the account still owns. None means it owns nothing to sell."""
        done = self._find(instrument, client_id)
        if done and done.qty > 0:
            return done
        if not self.coins:
            self._load_coins()
        text = floor_to(min(qty, self.owned(instrument)), self.coins.get(instrument, (0.0001, 0.0))[0])
        return self._place(instrument, "SELL", text, client_id) if float(text) > 0 else None


class BinanceTestnet(Broker):
    id, label, base, quote = "binance_testnet", "Binance Testnet", "https://testnet.binance.vision", "USDT"
    env = ("BINANCE_TESTNET_KEY", "BINANCE_TESTNET_SECRET")
    signup = "https://testnet.binance.vision"
    fee_pct = 0.10
    note = "All 10 coins, play money. Binance wipes test accounts about once a month."
    _skew = 0.0  # exchange clock minus PC clock, in ms

    def _symbol(self, instrument: str) -> str:
        return f"{instrument[:-3]}USDT"

    def _call(self, method: str, path: str, params: Optional[dict] = None, retry: bool = True) -> tuple[int, Any]:
        query = urlencode({**(params or {}), "recvWindow": 10000, "timestamp": int(time.time() * 1000 + self._skew)})
        sig = hmac.new(self._secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        status, body = self._send(method, f"{self.base}{path}?{query}&signature={sig}", {"X-MBX-APIKEY": self._key}, None)
        if retry and isinstance(body, dict) and body.get("code") == -1021:  # PC clock is off: use the exchange's (nothing was executed)
            _, t = self._send("GET", f"{self.base}/api/v3/time", {}, None)
            self._skew = t["serverTime"] - time.time() * 1000
            return self._call(method, path, params, retry=False)
        if isinstance(body, dict) and body.get("code") in (-2014, -2015):
            status = 401
        return status, body

    def _load_coins(self) -> None:
        try:
            status, info = self._send("GET", f"{self.base}/api/v3/exchangeInfo", {}, None)
        except (OSError, ValueError) as exc:
            raise BrokerError(f"{self.label} did not answer.") from exc
        if status >= 400:
            raise BrokerError(f"{self.label} is busy (HTTP {status}).")
        by = {s["symbol"]: s for s in info["symbols"] if s["status"] == "TRADING"}
        for c in CRYPTO:
            if s := by.get(self._symbol(c)):
                f = {x["filterType"]: x for x in s["filters"]}
                self.coins[c] = (float(f["LOT_SIZE"]["stepSize"]), float(f.get("NOTIONAL", {}).get("minNotional", 5)))

    def _balances(self) -> dict[str, float]:
        a = self._ok("GET", "/api/v3/account", {"omitZeroBalances": "true"})
        return {b["asset"]: float(b["free"]) for b in a["balances"]}

    def _account(self) -> dict:
        return {"number": "", "cash": self._balances().get("USDT", 0.0), "equity": None, "currency": "USDT"}

    def owned(self, instrument: str) -> float:
        return self._balances().get(instrument[:-3], 0.0)

    @staticmethod
    def _fill(o: dict) -> Fill:
        qty = float(o.get("executedQty") or 0)
        return Fill(qty, float(o.get("cummulativeQuoteQty") or 0) / qty if qty else 0.0, str(o.get("orderId", "")))

    def _find(self, instrument: str, client_id: str) -> Optional[Fill]:
        status, body = self._request("GET", "/api/v3/order", {"symbol": self._symbol(instrument), "origClientOrderId": client_id})
        if status >= 400:
            if body.get("code") == -2013:
                return None
            raise BrokerRefused(f"{self.label}: {self._reason(status, body)}")
        return self._fill(body)

    def _submit(self, instrument: str, side: str, qty: str, client_id: str) -> Fill:
        return self._fill(self._ok("POST", "/api/v3/order", {"symbol": self._symbol(instrument), "side": side, "type": "MARKET", "quantity": qty,
                                                             "newClientOrderId": client_id, "newOrderRespType": "FULL"}))


class AlpacaPaper(Broker):
    id, label, base, quote = "alpaca", "Alpaca Paper", "https://paper-api.alpaca.markets", "USD"
    env = ("ALPACA_PAPER_KEY", "ALPACA_PAPER_SECRET")
    signup = "https://app.alpaca.markets/signup"
    fee_pct = 0.25
    note = "US broker, play money. It trades fewer coins than Binance."
    LIVE = {"new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "held", "pending_cancel"}

    def _call(self, method: str, path: str, params: Optional[dict] = None) -> tuple[int, Any]:
        head = {"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret}
        if method == "POST":
            return self._send(method, self.base + path, {**head, "Content-Type": "application/json"}, json.dumps(params or {}).encode())
        return self._send(method, self.base + path + (f"?{urlencode(params)}" if params else ""), head, None)

    def _load_coins(self) -> None:
        for a in self._ok("GET", "/v2/assets", {"asset_class": "crypto", "status": "active"}):
            c = a["symbol"].replace("/", "")
            if c in CRYPTO and a.get("tradable"):
                self.coins[c] = (float(a.get("min_trade_increment") or 0.0001), 10.0)

    def _account(self) -> dict:
        a = self._ok("GET", "/v2/account")
        if a.get("trading_blocked") or a.get("account_blocked"):
            raise BrokerRefused(f"{self.label}: trading is blocked on this account.")
        return {"number": "…" + str(a.get("account_number", ""))[-4:], "cash": float(a["cash"]), "equity": float(a["equity"]), "currency": a.get("currency", "USD")}

    def owned(self, instrument: str) -> float:
        status, body = self._request("GET", f"/v2/positions/{instrument}")
        if status == 404:
            return 0.0
        if status >= 400:
            raise BrokerRefused(f"{self.label}: {self._reason(status, body)}")
        return float(body.get("qty_available") or body.get("qty") or 0)

    @staticmethod
    def _fill(o: dict) -> Fill:
        return Fill(float(o.get("filled_qty") or 0), float(o.get("filled_avg_price") or 0), str(o.get("id", "")))

    def _settle(self, order: dict) -> Fill:
        """Market orders fill at once; wait a little, then cancel whatever is left."""
        path = f"/v2/orders/{order['id']}"
        for _ in range(12):
            if order.get("status") not in self.LIVE:
                return self._fill(order)
            time.sleep(0.5 if self._send is _http else 0)
            order = self._ok("GET", path)
        self._request("DELETE", path)
        for _ in range(6):
            order = self._ok("GET", path)
            if order.get("status") not in self.LIVE:
                return self._fill(order)
            time.sleep(0.5 if self._send is _http else 0)
        raise BrokerError(f"{self.label} has not finished the order yet.")

    def _find(self, instrument: str, client_id: str) -> Optional[Fill]:
        status, body = self._request("GET", "/v2/orders:by_client_order_id", {"client_order_id": client_id})
        if status == 404:
            return None
        if status >= 400:
            raise BrokerRefused(f"{self.label}: {self._reason(status, body)}")
        return self._settle(body)

    def _submit(self, instrument: str, side: str, qty: str, client_id: str) -> Fill:
        return self._settle(self._ok("POST", "/v2/orders", {"symbol": f"{instrument[:-3]}/USD", "qty": qty, "side": side.lower(), "type": "market",
                                                             "time_in_force": "gtc", "client_order_id": client_id}))


BROKERS: dict[str, type[Broker]] = {b.id: b for b in (BinanceTestnet, AlpacaPaper)}
