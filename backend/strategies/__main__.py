"""Test a plug-in strategy from the command line, with all coins sharing one account.

    python -m backend.strategies backtest intraday_pullback --days 90
    python -m backend.strategies backtest intraday_pullback --coins BTCUSD,ETHUSD --set min_rr=2 --set risk_pct=0.25
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from ..config import EXCHANGE_FEE_PCT, settings
from ..core.exchange import ExchangeFeed
from . import STRATEGIES
from .backtest import run
from .universe import Universe


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.strategies", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["list", "backtest"])
    ap.add_argument("strategy", nargs="?", choices=list(STRATEGIES))
    ap.add_argument("--coins", default="", help="comma list; default: every coin in the coin list")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--exchange", default="binance", choices=["binance", "coinbase"])
    ap.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")
    ap.add_argument("--out", default="", help="folder for the report; default backend/strategy_results")
    a = ap.parse_args()
    if a.command == "list" or not a.strategy:
        for s in STRATEGIES.values():
            print(f"{s.id}: {s.description}")
            for row in s.options.describe():
                print(f"  {row['key']:<20} {row['default']:<8g} {row['text']}")
        return 0
    s, universe, feed = STRATEGIES[a.strategy], Universe.load(), ExchangeFeed(a.exchange)
    options, errors = s.options.updated(dict(x.partition("=")[::2] for x in a.set))
    listed = {c for _, coins in universe.snapshots for c in coins}
    coins = [c for c in (a.coins.upper().split(",") if a.coins else feed.instruments) if a.coins or c in listed]
    errors += [f"{c} is not in the coin list or not on {feed.label}." for c in coins if c not in listed or c not in feed.instruments]
    if errors or a.days < 1:
        ap.error(" ".join(errors) or "--days must be at least 1")
    history = {}
    for c in coins:
        print(f"Loading {c}...", flush=True)
        history[c] = feed.history(c, a.days + s.warmup_days)
    end = max(b[-1]["time"] for b in history.values() if b)
    res = run(s, history, options, settings.starting_balance, EXCHANGE_FEE_PCT[a.exchange], end - a.days * 86400, universe)
    st = res["stats"]
    print(f"\n[{s.id}] {len(coins)} coin(s), {res['days']} days, {a.exchange}, fee {res['fee_pct']}% + spread + {options.slippage_pct}% slippage per order")
    print(f"Return {st['return_pct']}% · {st['trades']} trades · win rate {st['win_rate']}% · profit factor {st['profit_factor']} · max drawdown {st['max_drawdown_pct']}%")
    for name, key in (("First 70%", "first_70pct"), ("Last 30%", "last_30pct")):
        print(f"{name}: {res[key]['trades']} trades, ${res[key]['net_pnl']:,.2f}")
    for c, r in res["per_coin"].items():
        print(f"  {c:<8} {r['trades']:>4} trades  win {r['win_rate']:>5}%  ${r['net_pnl']:>10,.2f}")
    print("Not traded:", res["skip_reasons"], res["veto_reasons"])
    folder = Path(a.out) if a.out else Path(__file__).resolve().parent.parent / "strategy_results"
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{s.id}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    file.write_text(json.dumps(res, indent=1), encoding="utf-8")
    print("\n".join([*res["warnings"], res["disclaimer"], f"Report: {file}"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
