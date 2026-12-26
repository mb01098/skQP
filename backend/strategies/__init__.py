"""Plug-in strategies. To add one: write a ``Strategy`` subclass in this folder and list it in ``STRATEGIES``.

It can then be chosen per coin, or as the default, while the app runs, and tested in the Backtest Lab. Every
plug-in trades its own simulated account (see desk.py). The daily trend and the 5-minute sweep are built in and do
not pass through here.
"""
from __future__ import annotations

from .base import Strategy
from .intraday_pullback import IntradayPullback

STRATEGIES: dict[str, Strategy] = {s.id: s for s in (IntradayPullback(),)}
BUILTIN: dict[str, str] = {"trend": "Daily trend (buy only)", "sweep": "5-minute sweep"}


def known(strategy: str) -> bool:
    return strategy in BUILTIN or strategy in STRATEGIES
